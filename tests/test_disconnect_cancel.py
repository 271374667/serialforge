"""Regression tests for Windows pyserial cancellation during disconnect."""

from __future__ import annotations

import threading
from typing import cast

import pytest
import serial

from serialforge import ConnectionState, DeviceInfo, SerialForge
from serialforge.advanced import ClosePlan, FramingConfig, SerialConfig
from serialforge.enums import FramingMode
from serialforge.errors import CommandExecutionError
from serialforge.transport import PortRegistry, SerialTransport
from tests.support import SimulatedDevice, use_fake_backend
from tests.support.cancel_fault import CancelFaultBackend
from tests.support.fake_serial import FakeSerial
from tests.test_command_dispatcher import VERSION


def forge_for() -> SerialForge:
    """Create one synthetic model without settle or recovery delays."""
    forge = SerialForge(application="core")
    forge.add_device(
        "synthetic",
        baudrates=[115200],
        probe=VERSION,
        commands=[VERSION],
        framing=FramingConfig(
            mode=FramingMode.SILENCE_GAP, silence_gap_s=0.08
        ),
        serial=SerialConfig(settle_time_s=0),
    )
    return forge


def target(port: str) -> DeviceInfo:
    """Describe an explicit synthetic device on ``port``."""
    return DeviceInfo(port=port, model_name="synthetic", baudrate=115200)


def backend_for(port: str) -> CancelFaultBackend:
    """Create a backend whose cancellation always raises TypeError."""
    return CancelFaultBackend(
        SimulatedDevice(
            1,
            2,
            port=port,
            baudrate=115200,
            responses={b"Version\r\n": b"Software version 1.02"},
        )
    )


def test_cancel_without_in_flight_io_never_reaches_pyserial() -> None:
    """Skip pyserial cancellation when no read or write is pending."""
    connection = FakeSerial()
    connection.cancel_error = TypeError(
        "byref() argument must be a ctypes instance, not 'NoneType'"
    )
    transport = SerialTransport(cast(serial.Serial, connection))
    transport.cancel_read()
    transport.cancel_write()
    assert connection.cancel_read_calls == 0
    assert connection.cancel_write_calls == 0


def test_cancel_tolerates_missing_overlapped_io_race() -> None:
    """Treat serialwin32's None-overlapped TypeError as a benign race."""
    connection = FakeSerial()
    connection.block_reads = True
    connection.cancel_error = TypeError(
        "byref() argument must be a ctypes instance, not 'NoneType'"
    )
    transport = SerialTransport(cast(serial.Serial, connection))
    reader = threading.Thread(target=transport.read, args=(1, 1.0))
    reader.start()
    try:
        assert connection.read_entered.wait(1)
        transport.cancel_read()
    finally:
        connection.read_release.set()
        reader.join(2)
    assert connection.cancel_read_calls == 1
    assert not reader.is_alive()


def test_cancel_does_not_swallow_real_driver_errors() -> None:
    """Propagate a genuine driver error instead of hiding it as a race."""
    connection = FakeSerial()
    connection.block_reads = True
    connection.cancel_error = OSError("driver handle is gone")
    transport = SerialTransport(cast(serial.Serial, connection))
    reader = threading.Thread(target=transport.read, args=(1, 1.0))
    reader.start()
    try:
        assert connection.read_entered.wait(1)
        with pytest.raises(OSError, match="driver handle is gone"):
            transport.cancel_read()
    finally:
        connection.read_release.set()
        reader.join(2)


def test_close_is_idempotent_and_blocks_later_cancel() -> None:
    """Forget the handle after close so repeated cleanup cannot touch it."""
    connection = FakeSerial()
    transport = SerialTransport(cast(serial.Serial, connection))
    transport.close()
    transport.close()
    assert connection.close_calls == 1
    transport.cancel_read()
    transport.cancel_write()
    assert connection.cancel_read_calls == 0
    assert connection.cancel_write_calls == 0
    with pytest.raises(RuntimeError, match="not open"):
        transport.read(1, 0.0)


def test_disconnect_survives_cancel_type_error_and_releases_resources() -> (
    None
):
    """Join the worker and reach DISCONNECTED despite failed cancellations."""
    port = "CANCEL-DISCONNECT"
    backend = backend_for(port)
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(target(port))
        core = forge._core
        assert core is not None
        worker = core._worker
        assert worker is not None
        transport = backend.handles[-1]
        forge.disconnect()
        assert forge.state is ConnectionState.DISCONNECTED
        assert not worker.isRunning()
        assert worker.resources_released
        assert transport.closed
        assert transport.cancel_read_count >= 1
        assert transport.cancel_write_count >= 1
        assert worker.cleanup_error.startswith("read cancellation:")
        assert not PortRegistry.is_owned(port)


def test_cleanup_survives_cancel_type_error_and_reports_it() -> None:
    """Keep the controlled cleanup batch running when cancellation fails."""
    port = "CANCEL-CLEANUP"
    backend = backend_for(port)
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(target(port))
        core = forge._core
        assert core is not None
        worker = core._worker
        assert worker is not None
        with pytest.raises(CommandExecutionError) as caught:
            forge.close_sync(ClosePlan((b"Version",), timeout_s=0.5))
        report = caught.value.result.data[0]
        assert report.released
        assert report.cleanup_results
        assert report.cleanup_results[0].ok
        assert "read cancellation" in report.error_message
        assert not worker.isRunning()
        assert not PortRegistry.is_owned(port)
        forge.disconnect()


def test_disconnect_remains_repeatable_across_reconnects() -> None:
    """Reopen the same synthetic port after each failed cancellation."""
    port = "CANCEL-RECONNECT"
    backend = backend_for(port)
    with use_fake_backend(backend):
        forge = forge_for()
        for _ in range(3):
            forge.connect_sync(target(port))
            assert forge.send_sync(VERSION).ok
            forge.disconnect()
            forge.disconnect()
            assert forge.state is ConnectionState.DISCONNECTED
        assert len(backend.handles) == 3
        assert all(handle.closed for handle in backend.handles)
        assert not PortRegistry.is_owned(port)
