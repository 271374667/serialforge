"""Cancellation failures shaped like pyserial 3.5 on Windows."""

from __future__ import annotations

from collections.abc import Mapping

from serialforge.protocols import TransportProtocol
from tests.support.fake_backend import FakeBackend
from tests.support.fake_transport import FakeTransport
from tests.support.simulated_device import SimulatedDevice

WINDOWS_CANCEL_ERROR = TypeError(
    "byref() argument must be a ctypes instance, not 'NoneType'"
)


class CancelFaultTransport(FakeTransport):
    """Raise the Windows cancellation failure until the test clears it."""

    def __init__(
        self, device: SimulatedDevice, baudrate: int | None = None
    ) -> None:
        """Wrap the fake transport with scripted cancellation failures."""
        super().__init__(device, baudrate)
        self.cancel_error: BaseException | None = WINDOWS_CANCEL_ERROR
        self.cancel_read_count: int = 0
        self.cancel_write_count: int = 0

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def cancel_read(self) -> None:
        """Fail like serialwin32 before any cancellation is accepted."""
        self.cancel_read_count += 1
        if self.cancel_error is not None:
            raise self.cancel_error
        super().cancel_read()

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def cancel_write(self) -> None:
        """Fail like serialwin32 before any cancellation is accepted."""
        self.cancel_write_count += 1
        if self.cancel_error is not None:
            raise self.cancel_error
        super().cancel_write()


class CancelFaultBackend(FakeBackend):
    """Open cancellable fault transports for one simulated device."""

    def __init__(self, device: SimulatedDevice) -> None:
        """Retain the simulated device and every opened handle."""
        super().__init__([device])
        self.device: SimulatedDevice = device
        self.handles: list[CancelFaultTransport] = []

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def open(
        self, port: str, params: Mapping[str, object]
    ) -> TransportProtocol:
        """Keep the open path identical apart from the transport type."""
        device = next(
            (item for item in self.devices if item.port == port), None
        )
        if device is None:
            raise OSError(f"simulated port not found: {port}")
        raw_rate = params.get("baudrate")
        baudrate = raw_rate if isinstance(raw_rate, int) else None
        transport = CancelFaultTransport(device, baudrate)
        self.handles.append(transport)
        self.transports.append(transport)
        return transport


__all__ = ["CancelFaultBackend", "CancelFaultTransport"]
