"""Exercise exact bytes, bounded incremental plugins and shared scheduling."""

from __future__ import annotations

import threading
import time

import pytest

from serialforge import DeviceInfo, SerialForge
from serialforge.advanced import (
    ByteRequest,
    CompletionReason,
    FramingConfig,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.errors import FramingError, RecoverableFramingError
from serialforge.qt_core import QCoreApplication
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


def test_write_timeout_retains_known_prefix_and_reason() -> None:
    dispatcher, _, _, results, _, _ = make_dispatcher()
    accepted = [False]

    def write(data: bytes) -> int:
        if not accepted[0]:
            accepted[0] = True
            return 1
        raise TimeoutError("driver blocked")

    dispatcher._write = write
    dispatcher.submit(b"\x00\xff")
    dispatcher.pump()
    assert results[0].sent == b"\x00"
    assert results[0].completion_reason is CompletionReason.WRITE_TIMEOUT


def test_factory_exception_is_a_framing_error() -> None:
    def broken(config: FramingConfig) -> MixedFramer:
        raise ValueError("factory bug")

    with pytest.raises(FramingError, match="factory bug"):
        FrameSplitter(FramingConfig(factory=broken))


@pytest.mark.parametrize("binary", [True, False])
def test_reply_before_write_returns_retains_confirmed_sent_bytes(
    binary: bool,
) -> None:
    dispatcher, registry, _, results, _, _ = make_dispatcher()
    registry.register(VERSION)
    reply = b"\xff" if binary else b"Software version 1.02"

    def write(data: bytes) -> int:
        dispatcher.receive_frame(reply)
        assert results == []
        return len(data)

    dispatcher._write = write
    request = ByteRequest(b"binary", lambda frame: True, count=1)
    dispatcher.submit(request if binary else VERSION)
    dispatcher.pump()
    assert results[0].sent == (b"binary" if binary else b"Version\r\n")
    assert results[0].raw_frames == (reply,)
    assert results[0].complete


WIRE = b"OK\r\n@8:\r\n\x00\xfftest@0:!NEXT\r\n"


@pytest.mark.parametrize("split", range(len(WIRE) + 1))
def test_mixed_lengths_survive_every_boundary_and_coalescing(
    split: int,
) -> None:
    splitter = FrameSplitter(FramingConfig(factory=MixedFramer))
    frames = splitter.feed(WIRE[:split]) + splitter.feed(WIRE[split:])
    assert frames == [b"OK", b"@8:\r\n\x00\xfftest", b"@0:", b"!", b"NEXT"]


def test_bytewise_empty_payload_timeout_reset_and_independent_instances() -> (
    None
):
    now = [0.0]
    config = FramingConfig(
        factory=lambda config: MixedFramer(config, clock=lambda: now[0])
    )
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
        # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
        def feed(self, data: bytes) -> list[bytes]:
            raise ValueError("plugin bug")

    with pytest.raises(FramingError, match="plugin bug"):
        FrameSplitter(FramingConfig(factory=Broken)).feed(b"x")
    splitter = FrameSplitter(
        FramingConfig(factory=MixedFramer, max_frame_length=4)
    )
    with pytest.raises(FramingError, match="limit"):
        splitter.feed(b"@99:")
    with pytest.raises(FramingError, match="max_buffer_bytes"):
        FrameSplitter(
            FramingConfig(factory=MixedFramer, max_buffer_bytes=4)
        ).feed(b"12345")


def test_public_bytes_send_after_model_seal() -> None:
    forge = SerialForge(application="core")
    forge.add_device(
        "synthetic",
        baudrates=[115200],
        probe=VERSION,
        serial=SerialConfig(settle_time_s=0),
    )
    backend = FakeBackend([SimulatedDevice(1, 2, port="SYNTH")])
    with use_fake_backend(backend):
        forge.connect_sync(
            DeviceInfo(port="SYNTH", baudrate=115200, model_name="synthetic")
        )
        try:
            message = forge.send_sync(b"\x00\xff\r\n")
            assert message.sent == b"\x00\xff\r\n"
        finally:
            forge.disconnect()


def test_matching_silence_ignores_continuous_unrelated_notifications() -> None:
    dispatcher, _, _, results, _, now = make_dispatcher()
    dispatcher.submit(
        ByteRequest(
            b"query", lambda frame: frame.startswith(b"@"), silence_s=0.1
        )
    )
    dispatcher.pump()
    dispatcher.receive_frame(b"@0:")
    for instant in (0.04, 0.08, 0.12):
        now[0] = instant
        dispatcher.receive_frame(b"notification\xff")
    assert results[0].raw_frames == (b"@0:",)
    assert results[0].complete
    assert results[0].completion_reason is CompletionReason.IDLE


def test_empty_value_is_success_but_absent_or_partial_frames_fail() -> None:
    dispatcher, _, _, results, _, now = make_dispatcher()
    dispatcher.submit(
        ByteRequest(
            b"query",
            lambda frame: True,
            parser=lambda frame: frame[3:],
            count=1,
        )
    )
    dispatcher.pump()
    dispatcher.receive_frame(b"@0:")
    assert results[0].data == [b""]
    assert results[0].complete
    dispatcher.submit(
        ByteRequest(b"query", lambda frame: True, count=2, silence_s=0.1)
    )
    dispatcher.pump()
    dispatcher.receive_frame(b"\x00\xff\r\n")
    now[0] = 0.11
    dispatcher.pump()
    assert results[-1].raw_frames == (b"\x00\xff\r\n",)
    assert not results[-1].ok
    assert not results[-1].complete
    assert results[-1].completion_reason is CompletionReason.IDLE_TIMEOUT
    now[0] = 1.0
    dispatcher.submit(
        ByteRequest(b"query", lambda frame: True, response_timeout_s=0.1)
    )
    dispatcher.pump()
    now[0] = 1.11
    dispatcher.pump()
    assert not results[-1].ok
    assert results[-1].raw_frames == ()


def test_queue_and_post_write_protocol_budgets_are_independent() -> None:
    dispatcher, registry, writes, results, _, now = make_dispatcher()
    registry.register(VERSION)
    first = dispatcher.submit(VERSION)
    dispatcher.submit(
        ByteRequest(b"expires", lambda frame: True, queue_timeout_s=0.1)
    )
    dispatcher.submit(
        ByteRequest(
            b"later", lambda frame: True, response_timeout_s=0.2, count=1
        )
    )
    dispatcher.pump()
    now[0] = 0.11
    dispatcher.pump()
    assert results[0].sent == b""
    assert results[0].completion_reason is CompletionReason.QUEUE_TIMEOUT
    dispatcher.cancel_ticket(first)
    now[0] = 10.0
    dispatcher.pump()
    assert writes == [b"Version\r\n", b"later"]
    now[0] = 10.1
    dispatcher.receive_frame(b"\xff")
    assert results[-1].ok


def test_protocol_budget_starts_after_partial_write_and_until_is_bytes() -> (
    None
):
    dispatcher, _, _, results, _, now = make_dispatcher()

    def write(data: bytes) -> int:
        now[0] += 0.25
        return 1

    dispatcher._write = write
    dispatcher.submit(
        ByteRequest(
            b"1234",
            lambda frame: True,
            response_timeout_s=0.1,
            silence_s=None,
            until=lambda frames: frames[-1] == b"\xff",
        )
    )
    dispatcher.pump()
    assert now[0] == 1.0
    now[0] = 1.05
    dispatcher.receive_frame(b"\x00")
    dispatcher.receive_frame(b"\xff")
    assert results[0].ok and results[0].complete
    assert results[0].raw_frames == (b"\x00", b"\xff")


def test_cancelled_bytes_isolate_late_reply_and_collection_is_bounded() -> None:
    dispatcher, _, writes, results, _, now = make_dispatcher()
    ticket = dispatcher.submit(ByteRequest(b"old", lambda frame: True, count=1))
    dispatcher.pump()
    dispatcher.cancel_ticket(ticket)
    dispatcher.submit(ByteRequest(b"new", lambda frame: True, count=1))
    dispatcher.receive_frame(b"late")
    dispatcher.pump()
    assert writes == [b"old"]
    now[0] = 0.21
    dispatcher.pump()
    dispatcher.receive_frame(b"current")
    assert results[-1].raw_frames == (b"current",)
    assert results[-1].ok
    dispatcher.submit(ByteRequest(b"limit", lambda frame: True, max_frames=1))
    dispatcher.pump()
    dispatcher.receive_frame(b"1")
    dispatcher.receive_frame(b"2")
    assert not results[-1].ok
    assert results[-1].raw_frames == (b"1", b"2")


def test_matching_failure_and_bad_partial_frame_keep_original_bytes() -> None:
    dispatcher, _, _, results, _, now = make_dispatcher()

    def broken(frame: bytes) -> bool:
        raise ValueError("bad predicate")

    dispatcher.submit(ByteRequest(b"x", broken))
    dispatcher.pump()
    dispatcher.receive_frame(b"\x00\xff")
    assert results[-1].raw_frames == (b"\x00\xff",)
    now[0] = 0.21
    dispatcher.submit(ByteRequest(b"y", lambda frame: True))
    dispatcher.pump()
    dispatcher.fail_byte_frames(
        RecoverableFramingError("half packet", b"@9:\xff")
    )
    assert results[-1].raw_frames == (b"@9:\xff",)
    assert "half packet" in (results[-1].error_message or "")


def test_queue_overload_is_an_observable_terminal_result() -> None:
    dispatcher, _, _, results, _, _ = make_dispatcher(
        runtime=RuntimeConfig(queue_limit=1)
    )
    dispatcher.submit(b"first")
    dispatcher.submit(b"second")
    assert not results[-1].ok
    assert dispatcher.stats().rejected_commands == 1


def test_public_transaction_and_frame_observer_deliver_each_frame_on_main() -> (
    None
):
    forge = SerialForge(application="core")
    forge.add_device(
        "mixed",
        baudrates=[115200],
        probe=VERSION,
        serial=SerialConfig(settle_time_s=0),
        framing=FramingConfig(factory=MixedFramer),
    )
    backend = FakeBackend(
        [SimulatedDevice(1, 2, port="SYNTH", responses={b"query": WIRE})]
    )
    frames: list[bytes] = []
    threads: list[threading.Thread] = []

    def observe(batch: tuple[bytes, ...]) -> None:
        frames.extend(batch)
        threads.append(threading.current_thread())

    forge.frames_received.connect(observe)
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo(port="SYNTH", model_name="mixed"))
        try:
            result = forge.send_sync(
                ByteRequest(
                    b"query",
                    lambda frame: frame.startswith(b"@"),
                    parser=lambda frame: frame.split(b":", 1)[1],
                    count=2,
                )
            )
            assert result.data == [b"\r\n\x00\xfftest", b""]
            end = time.monotonic() + 1
            while len(frames) < 5 and time.monotonic() < end:
                QCoreApplication.processEvents()
                time.sleep(0.002)
            assert frames == [
                b"OK",
                b"@8:\r\n\x00\xfftest",
                b"@0:",
                b"!",
                b"NEXT",
            ]
            assert threads and all(
                item is threading.main_thread() for item in threads
            )
            old = len(frames)
            backend.transports[-1].inject(b"old\n")
            time.sleep(0.02)
            forge.disconnect()
            QCoreApplication.processEvents()
            assert len(frames) == old
        finally:
            forge.disconnect()


def test_idle_plugin_timeout_finishes_byte_call_and_reader_recovers() -> None:
    forge = SerialForge(application="core")
    forge.add_device(
        "mixed",
        baudrates=[115200],
        probe=VERSION,
        serial=SerialConfig(settle_time_s=0),
        framing=FramingConfig(factory=MixedFramer),
    )
    backend = FakeBackend(
        [
            SimulatedDevice(
                1,
                2,
                port="SYNTH",
                responses={b"half": b"@9:\xff", b"ok": b"@0:"},
            )
        ]
    )
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo(port="SYNTH", model_name="mixed"))
        try:
            call = forge.send_async(ByteRequest(b"half", lambda frame: True))
            assert call._done_event.wait(1)
            assert not call.terminal_result().ok
            assert call.terminal_result().raw_frames == (b"@9:\xff",)
            assert forge.stats().framing_errors == 1
            assert forge.send_sync(
                ByteRequest(b"ok", lambda frame: True, count=1)
            ).ok
        finally:
            forge.disconnect()


def test_frame_observer_is_bounded_and_reports_drops() -> None:
    forge = SerialForge(application="core")
    forge._runtime = RuntimeConfig(event_queue_high_water=2)
    frames: list[bytes] = []
    forge.frames_received.connect(lambda batch: frames.extend(batch))
    for frame in (b"1", b"2", b"3", b""):
        forge._on_frame(frame)
    assert forge.stats().dropped_frames == 2
    QCoreApplication.processEvents()
    assert frames == [b"3", b""]
