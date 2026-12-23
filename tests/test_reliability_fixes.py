"""Regression coverage for reliability, lifecycle and hardening fixes."""

from __future__ import annotations

import gc
import time
import weakref
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

import pytest
from loguru import logger

from serialforge import (
    CommandStatus,
    ConnectionState,
    DeviceInfo,
    Message,
    SerialForge,
    Spec,
)
from serialforge.advanced import (
    ClosePlan,
    FramingConfig,
    ProbeSpec,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.connection import connection_worker
from serialforge.diagnostics import TrafficLogger
from serialforge.discovery import DeviceFinder
from serialforge.enums import Checksum, FramingMode, SendRoute
from serialforge.errors import (
    CommandError,
    CommandExecutionError,
    ConfigError,
    PortBusyError,
)
from serialforge.models import CommandSpec, DeviceProfile, LogConfig
from serialforge.qt_core import QCoreApplication, QEvent
from serialforge.transport import FrameSplitter, PortRegistry
from tests.support import (
    FakeBackend,
    FakeTransport,
    SimulatedDevice,
    use_fake_backend,
)
from tests.support.fault_backend import FaultBackend
from tests.support.fault_transport import FaultTransport

_APP: QCoreApplication | None = None
_READY = Spec("Probe", "READY")


def app() -> QCoreApplication:
    """Retain one QCoreApplication across tests in this module."""
    global _APP
    _APP = QCoreApplication.instance() or QCoreApplication([])
    return _APP


def wait(predicate: Any, timeout: float = 2.0) -> None:
    """Pump Qt events until the predicate is true or raises TimeoutError."""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app().processEvents()
        time.sleep(0.002)
    assert predicate()


@dataclass(frozen=True)
class UnresolvedInfo:
    """Carry an annotation that cannot be resolved for hint conversion."""

    value: MissingType  # noqa: F821  # ty: ignore[unresolved-reference]


def test_non_wrapping_parser_exception_becomes_parse_error() -> None:
    """Keep a bad application parser on the retained parse error path."""
    app()

    def boom(_text: str) -> str:
        raise KeyError("missing field")

    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="PARSER",
                baudrate=115200,
                responses={
                    b"Probe\r\n": b"READY\r\n",
                    b"Read\r\n": b"VALUE:42\r\n",
                    b"Ping\r\n": b"PONG\r\n",
                    b"Alarm\r\n": b"ALARM:7\r\n",
                },
            )
        ]
    )
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            serial=SerialConfig(settle_time_s=0),
        )
        model.add(_READY)
        bad = model.add("Read", r"VALUE:(?P<value>.+)", parser=boom)
        good = model.add("Ping", "PONG")
        alarm = model.add(
            pattern=r"ALARM:(?P<code>\d+)",
            parser=lambda _text: (_ for _ in ()).throw(KeyError("event")),
        )
        try:
            forge.connect_sync(
                DeviceInfo(port="PARSER", model_name="model", baudrate=115200)
            )
            call = forge.send_async(bad, timeout_s=1.0)
            wait(lambda: call.done)
            assert call.terminal_result().status is CommandStatus.PARSE_ERROR
            assert forge.state is ConnectionState.CONNECTED
            assert forge.send_sync(good, wait_timeout_s=1.0).status is (
                CommandStatus.OK
            )
            backend.transports[-1].inject(b"ALARM:7\r\n")
            time.sleep(0.05)
            assert forge.state is ConnectionState.CONNECTED
            assert forge.send_sync(good, wait_timeout_s=1.0).status is (
                CommandStatus.OK
            )
            assert alarm is not None
        finally:
            forge.disconnect()


def test_parser_result_hint_failure_is_parse_error_not_disconnect() -> None:
    """Convert an unresolvable dataclass annotation into a call failure."""
    app()
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="HINTS",
                baudrate=115200,
                responses={
                    b"Probe\r\n": b"READY\r\n",
                    b"Read\r\n": b"VALUE:42\r\n",
                },
            )
        ]
    )
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            serial=SerialConfig(settle_time_s=0),
        )
        model.add(_READY)
        read = model.add("Read", r"VALUE:(?P<value>.+)", UnresolvedInfo)
        try:
            forge.connect_sync(
                DeviceInfo(port="HINTS", model_name="model", baudrate=115200)
            )
            call = forge.send_async(read, timeout_s=1.0)
            wait(lambda: call.done)
            assert call.terminal_result().status is CommandStatus.PARSE_ERROR
            assert forge.state is ConnectionState.CONNECTED
        finally:
            forge.disconnect()


def test_reconnect_releases_replaced_handler_and_logging_objects() -> None:
    """Drop old handler, traffic logger and log manager after replacement."""
    app()
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="RELEASE",
                baudrate=115200,
                responses={b"Probe\r\n": b"READY\r\n"},
            )
        ]
    )
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            serial=SerialConfig(settle_time_s=0),
        )
        model.add(_READY)
        target = DeviceInfo(port="RELEASE", model_name="model", baudrate=115200)
        try:
            forge.connect_sync(target)
            old_core = forge._core
            assert old_core is not None
            refs = (
                weakref.ref(old_core),
                weakref.ref(old_core._traffic),
                weakref.ref(old_core._traffic._manager),
                weakref.ref(old_core._dispatcher),
                weakref.ref(old_core._worker),
            )
            del old_core
            forge.connect_sync(target)
            for _ in range(5):
                app().processEvents()
                app().sendPostedEvents(None, QEvent.Type.DeferredDelete)
            gc.collect()
            assert all(reference() is None for reference in refs)
        finally:
            forge.disconnect()


class _FailingCloseTransport(FaultTransport):
    """Raise on close until its failure budget is exhausted."""

    def __init__(
        self, device: SimulatedDevice, baudrate: int | None = None
    ) -> None:
        super().__init__(device, baudrate)
        self.failures_left: int = 100000

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def close(self) -> None:
        """Fail bounded shutdown retries until the test releases the flag."""
        if self.failures_left > 0:
            self.failures_left -= 1
            raise OSError("injected close failure")
        super().close()


class _FailingCloseBackend(FaultBackend):
    """Own handles whose close keeps failing during shutdown."""

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def open(
        self, port: str, params: Mapping[str, object]
    ) -> _FailingCloseTransport:
        """Create one failing-close handle without simulated open blocking."""
        self.attempts.append(port)
        rate = params["baudrate"]
        assert isinstance(rate, int)
        transport = _FailingCloseTransport(self.device, rate)
        self.handles.append(transport)
        self.transports.append(transport)
        return transport


def test_persistent_close_failure_is_bounded_without_false_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop retry loops at a deadline while retaining the live lease."""
    app()
    monkeypatch.setattr(connection_worker, "CLOSE_IO_RETRY_LIMIT_S", 0.05)
    monkeypatch.setattr(connection_worker, "CLOSE_IO_RETRY_INTERVAL_S", 0.005)
    backend = _FailingCloseBackend(SimulatedDevice(1, 2, port="CLOSE-FAIL"))
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            serial=SerialConfig(settle_time_s=0),
            runtime=RuntimeConfig(recovery=RuntimeConfig().recovery),
        )
        model.add(_READY)
        forge.connect_sync(
            DeviceInfo(port="CLOSE-FAIL", model_name="model", baudrate=115200)
        )
        core = forge._core
        assert core is not None
        worker = core._worker
        assert worker is not None
        started = time.monotonic()
        try:
            with pytest.raises(CommandExecutionError) as caught:
                forge.close_sync(ClosePlan(timeout_s=0.2))
            report = caught.value.result.data[0]
            assert not report.released
            assert "close" in report.error_message
            assert PortRegistry.is_owned("CLOSE-FAIL")
            assert time.monotonic() - started < 1.5
            assert not worker.isRunning()
        finally:
            handle = cast(_FailingCloseTransport, backend.handles[-1])
            handle.failures_left = 0
            handle.close()
            PortRegistry.clear()


def test_adaptive_read_poll_uses_full_interval_for_line_framing() -> None:
    """Honor the adaptive poll interval above the old 50 ms cap."""

    class RecordingTransport(FakeTransport):
        """Record each read timeout issued by the read thread."""

        def __init__(
            self, device: SimulatedDevice, baudrate: int | None = None
        ) -> None:
            super().__init__(device, baudrate)
            self.timeouts: list[float] = []

        # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
        def read(self, size: int, timeout_s: float) -> bytes:
            """Record the timeout before delegating to the fake device."""
            self.timeouts.append(timeout_s)
            return super().read(size, timeout_s)

    class RecordingBackend(FakeBackend):
        """Expose a recorded handle for the read-loop timing assertion."""

        # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
        def open(
            self, port: str, params: Mapping[str, object]
        ) -> FakeTransport:
            """Create a recording transport for the requested port."""
            device = next(
                (item for item in self.devices if item.port == port), None
            )
            if device is None:
                raise OSError(f"simulated port not found: {port}")
            rate = params.get("baudrate")
            transport = RecordingTransport(
                device, rate if isinstance(rate, int) else None
            )
            self.transports.append(transport)
            return transport

    app()
    backend = RecordingBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="POLL",
                baudrate=115200,
                responses={b"Probe\r\n": b"READY\r\n"},
            )
        ]
    )
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            serial=SerialConfig(settle_time_s=0),
            framing=FramingConfig(mode=FramingMode.LINE),
        )
        model.add(_READY)
        try:
            forge.connect_sync(
                DeviceInfo(port="POLL", model_name="model", baudrate=115200)
            )
            core = forge._core
            assert core is not None
            for _ in range(5):
                core._dispatcher._latency.observe(0.5)
            transport = backend.transports[-1]
            assert isinstance(transport, RecordingTransport)
            wait(lambda: any(value > 0.06 for value in transport.timeouts))
        finally:
            forge.disconnect()


def test_bounded_main_thread_received_batch_reports_drops() -> None:
    """Bound queued raw lines and report the discarded oldest message."""
    app()
    forge = SerialForge(application="core")
    model = forge.add_device(
        "model",
        baudrates=[115200],
        probe=_READY,
        serial=SerialConfig(settle_time_s=0),
        runtime=RuntimeConfig(event_queue_high_water=2),
    )
    observed: list[Message[Any]] = []
    forge.received.connect(observed.append)
    try:
        forge._activate_model(model)
        forge._on_raw_receive(b"a\r\nb\r\nc\r\n")
        assert forge.stats().dropped_received == 1
        app().processEvents()
        assert [item.raw_data for item in observed] == [b"b\r\n", b"c\r\n"]
    finally:
        forge.disconnect()


def test_port_registry_normalizes_case_and_device_prefixes() -> None:
    """Treat Windows port name aliases as the same ownership key."""
    first = object()
    second = object()
    PortRegistry.clear()
    PortRegistry.acquire("COM3", first)
    try:
        with pytest.raises(PortBusyError):
            PortRegistry.acquire("com3", second)
        with pytest.raises(PortBusyError):
            PortRegistry.acquire("\\\\.\\COM3", second)
        PortRegistry.release("com3", first)
        assert not PortRegistry.is_owned("COM3")
    finally:
        PortRegistry.clear()


def test_framing_checksum_rejects_unimplemented_algorithm() -> None:
    """Reject silent checksum no-ops until framing verification exists."""
    assert FramingConfig().checksum is Checksum.NONE
    with pytest.raises(ConfigError, match="checksum"):
        FramingConfig(checksum=Checksum.SUM8)


def test_framing_and_profile_validation_rejects_bad_shapes() -> None:
    """Convert malformed configuration into ConfigError at construction."""
    with pytest.raises(ConfigError, match="markers"):
        FramingConfig(mode=FramingMode.DELIMITED)
    with pytest.raises(ConfigError, match="differ"):
        FramingConfig(
            mode=FramingMode.DELIMITED,
            start_marker=b"<",
            end_marker=b"<",
        )
    with pytest.raises(ConfigError, match="serial"):
        DeviceProfile(
            baudrates=[115200],
            probe=_READY,
            serial="bad",  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(ConfigError, match="runtime"):
        DeviceProfile(
            baudrates=[115200],
            probe=_READY,
            runtime="bad",  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(ConfigError, match="heartbeat"):
        DeviceProfile(
            baudrates=[115200],
            probe=_READY,
            heartbeat_s=float("nan"),
        )


def test_connect_target_list_validates_entries() -> None:
    """Reject non-DeviceInfo list entries with a typed ConfigError."""
    app()
    forge = SerialForge(application="core")
    forge.add_device(
        "model",
        baudrates=[115200],
        probe=_READY,
        serial=SerialConfig(settle_time_s=0),
    )
    try:
        with pytest.raises(ConfigError, match="DeviceInfo"):
            forge.connect_sync(["COM3"])  # ty: ignore[invalid-argument-type]
    finally:
        forge.disconnect()


def test_unencodable_command_text_is_command_error() -> None:
    """Keep encoding failures on the declaration/send error path."""
    app()
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="ASCII",
                baudrate=115200,
                responses={b"Probe\r\n": b"READY\r\n"},
            )
        ]
    )
    with use_fake_backend(backend):
        forge = SerialForge(application="core")
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_READY,
            encoding="ascii",
            serial=SerialConfig(settle_time_s=0),
        )
        command = model.add("中文", "OK")
        try:
            forge.connect_sync(
                DeviceInfo(port="ASCII", model_name="model", baudrate=115200)
            )
            with pytest.raises(CommandError, match="encoded"):
                forge.send_async(command)
        finally:
            forge.disconnect()


def test_probe_predicate_exception_skips_only_bad_candidate() -> None:
    """Isolate a candidate predicate failure from the rest of the scan."""
    app()

    def expect(text: str) -> bool:
        if text == "bad":
            raise ValueError("application predicate failed")
        return text == "OK"

    profile = DeviceProfile(
        baudrates=[115200],
        probe=ProbeSpec("Probe", expect, timeout_s=0.5),
        serial=SerialConfig(settle_time_s=0),
    )
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="BADPROBE",
                baudrate=115200,
                responses={b"Probe\r\n": b"bad\r\n"},
            ),
            SimulatedDevice(
                None,
                None,
                port="GOODPROBE",
                baudrate=115200,
                responses={b"Probe\r\n": b"OK\r\n"},
            ),
        ]
    )
    with use_fake_backend(backend):
        finder = DeviceFinder(profile)
        results = finder.find()
        assert [item.port for item in results] == ["GOODPROBE"]
        assert all(item.closed for item in backend.transports)
        assert not PortRegistry.is_owned("BADPROBE")
        assert not PortRegistry.is_owned("GOODPROBE")


def test_log_config_and_rows_reject_path_and_line_injection() -> None:
    """Reject path-like app names and escape port/annotation log fields."""
    with pytest.raises(ConfigError, match="path"):
        LogConfig(app_name="../outside")
    with pytest.raises(ConfigError, match="path"):
        LogConfig(app_name="a/b")
    traffic = TrafficLogger(LogConfig(enabled=True))
    captured: list[str] = []
    sink_id = logger.add(
        lambda message: captured.append(message.record["message"]),
        level="DEBUG",
    )
    try:
        command = CommandSpec("Version", name="bad|name\nline")
        traffic.record_tx("COM|1", b"Version", SendRoute.SPEC, command)
    finally:
        logger.remove(sink_id)
        traffic.close()
    assert "bad\\x7Cname\\nline" in captured[0]
    assert "COM\\x7C1" in captured[0]
    assert "\n" not in captured[0]


def test_periodic_flush_interval_distinguishes_framing_modes() -> None:
    """Keep prompt flushes only where silence or plugins require them."""
    line = FrameSplitter(FramingConfig(terminator=b"\n"))
    gap = FrameSplitter(
        FramingConfig(mode=FramingMode.SILENCE_GAP, silence_gap_s=0.1)
    )
    assert line.periodic_flush_interval_s() is None
    assert gap.periodic_flush_interval_s() == 0.05
