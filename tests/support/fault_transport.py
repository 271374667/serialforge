"""Inject driver submission races and blocked I/O without real ports."""

from __future__ import annotations

import threading

from tests.support.fake_transport import FakeTransport
from tests.support.simulated_device import SimulatedDevice


class FaultTransport(FakeTransport):
    """Emulate cancellation that affects submitted operations only."""

    def __init__(
        self, device: SimulatedDevice, baudrate: int | None = None
    ) -> None:
        super().__init__(device, baudrate)
        self.block_reads: bool = False
        self.ignore_cancel: bool = False
        self.read_entered: threading.Event = threading.Event()
        self.read_release: threading.Event = threading.Event()
        self.write_entered: threading.Event = threading.Event()
        self.write_release: threading.Event = threading.Event()
        self.block_payload: bytes | None = None
        self.cancel_read_count: int = 0
        self.cancel_write_count: int = 0
        self.min_read_cancels: int = 1
        self.writes: list[bytes] = []

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def read(self, size: int, timeout_s: float) -> bytes:
        """Hold reads until cancellation takes effect."""
        if self.block_reads:
            self.read_entered.set()
            self.read_release.wait(5)
            return b""
        return super().read(size, timeout_s)

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def write(self, data: bytes) -> int:
        """Hold selected writes until cancellation."""
        self.writes.append(data)
        if data == self.block_payload:
            self.write_entered.set()
            self.write_release.wait(5)
            return 0
        return super().write(data)

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def cancel_read(self) -> None:
        """Allow tests to lose the first cancellation or ignore all of them."""
        self.cancel_read_count += 1
        if (
            not self.ignore_cancel
            and self.cancel_read_count >= self.min_read_cancels
        ):
            self.block_reads = False
            self.read_release.set()
        super().cancel_read()

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def cancel_write(self) -> None:
        """Release submitted writes while preserving pre-submit behavior."""
        self.cancel_write_count += 1
        if self.write_entered.is_set() and not self.ignore_cancel:
            self.write_release.set()
        super().cancel_write()
