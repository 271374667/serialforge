"""Exercise exact bytes, bounded incremental plugins and shared scheduling."""

from __future__ import annotations

import pytest

from serialforge import DeviceInfo, SerialForge
from serialforge.advanced import FramingConfig, SerialConfig
from serialforge.errors import FramingError, RecoverableFramingError
from serialforge.transport import FrameSplitter
from tests.support import FakeBackend, SimulatedDevice, use_fake_backend
from tests.support.mixed_framer import MixedFramer
from tests.test_command_dispatcher import VERSION, make_dispatcher


def test_every_byte_is_sent_without_text_normalisation() -> None:
    """All 256 values, whitespace and invalid UTF-8 reach the shared writer."""
    dispatcher, _, writes, results, _, _ = make_dispatcher()
    data = bytes(range(256)) + b"\r\n\x00\xff \n"
    dispatcher.submit(data)
    assert writes == []
    dispatcher.pump()
    assert writes == [data]
    assert results[0].sent == data
    assert not results[0].complete


def test_partial_writes_resume_at_exact_offset() -> None:
    """Successful short writes must not duplicate prefixes or drop suffixes."""
    dispatcher, _, _, results, _, _ = make_dispatcher()
    accepted = bytearray()

    def write(data: bytes) -> int:
        accepted.extend(data[:1])
        return 1

    dispatcher._write = write
    data = bytes(range(256))
    dispatcher.submit(data)
    dispatcher.pump()
    assert bytes(accepted) == results[0].sent == data


def test_failed_short_write_keeps_confirmed_prefix() -> None:
    """A zero-progress write fails once with its accepted prefix preserved."""
    dispatcher, _, _, results, _, _ = make_dispatcher()
    counts = iter([2, 0])
    dispatcher._write = lambda data: next(counts)
    dispatcher.submit(b"\xff\x00\r\n")
    dispatcher.pump()
    assert results[0].sent == b"\xff\x00"
    assert not results[0].ok


def test_plain_bytes_wait_behind_existing_exclusive_transaction() -> None:
    dispatcher, registry, writes, _, _, _ = make_dispatcher()
    registry.register(VERSION)
    dispatcher.submit(VERSION)
    dispatcher.submit(b"\x00")
    dispatcher.pump()
    assert writes == [b"Version\r\n"]
    dispatcher.receive_frame(b"Software version 1.02")
    dispatcher.pump()
    assert writes[-1] == b"\x00"


WIRE = b"OK\r\n@8:\r\n\x00\xfftest@0:!NEXT\r\n"


@pytest.mark.parametrize("split", range(len(WIRE) + 1))
def test_mixed_lengths_survive_every_boundary_and_coalescing(split: int) -> None:
    splitter = FrameSplitter(FramingConfig(factory=MixedFramer))
    frames = splitter.feed(WIRE[:split]) + splitter.feed(WIRE[split:])
    assert frames == [b"OK", b"@8:\r\n\x00\xfftest", b"@0:", b"!", b"NEXT"]


def test_bytewise_empty_payload_timeout_reset_and_independent_instances() -> None:
    now = [0.0]
    config = FramingConfig(factory=lambda config: MixedFramer(config, clock=lambda: now[0]))
    a, b = FrameSplitter(config), FrameSplitter(config)
    assert a.feed(b"@2:\xff") == []
    assert b.feed(b"@0:") == [b"@0:"]
    now[0] = 0.11
    with pytest.raises(RecoverableFramingError) as caught:
        a.flush()
    assert caught.value.raw_data == b"@2:\xff"
    assert a.feed(b"@0:") == [b"@0:"]
    a.feed(b"half")
    a.reset()
    assert a.feed(b"OK\n") == [b"OK"]
    c = FrameSplitter(config)
    frames = []
    for value in WIRE:
        frames.extend(c.feed(bytes([value])))
    assert len(frames) == 5


def test_plugin_output_limits_and_unexpected_exception_are_explicit() -> None:
    class Broken(MixedFramer):
        def feed(self, data: bytes) -> list[bytes]:
            raise ValueError("plugin bug")

    with pytest.raises(FramingError, match="plugin bug"):
        FrameSplitter(FramingConfig(factory=Broken)).feed(b"x")
    splitter = FrameSplitter(FramingConfig(factory=MixedFramer, max_frame_length=4))
    with pytest.raises(FramingError, match="limit"):
        splitter.feed(b"@99:")
    with pytest.raises(FramingError, match="max_buffer_bytes"):
        FrameSplitter(FramingConfig(factory=MixedFramer, max_buffer_bytes=4)).feed(b"12345")


def test_public_bytes_send_after_model_seal() -> None:
    forge = SerialForge(application="core")
    forge.add_device("synthetic", baudrates=[115200], probe=VERSION,
                     serial=SerialConfig(settle_time_s=0))
    backend = FakeBackend([SimulatedDevice(1, 2, port="SYNTH")])
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo(port="SYNTH", baudrate=115200, model_name="synthetic"))
        try:
            message = forge.send_sync(b"\x00\xff\r\n")
            assert message.sent == b"\x00\xff\r\n"
        finally:
            forge.disconnect()
