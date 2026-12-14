"""Pyserial-shaped handle reproducing serialwin32 cancellation failures."""

from __future__ import annotations

import threading


class FakeSerial:
    """Emulate an opened handle whose overlapped I/O may already be gone."""

    def __init__(self) -> None:
        """Create a handle that accepts reads, writes and cancellation."""
        self.timeout: float = 0.0
        self.block_reads: bool = False
        self.read_entered: threading.Event = threading.Event()
        self.read_release: threading.Event = threading.Event()
        self.cancel_error: BaseException | None = None
        self.cancel_read_calls: int = 0
        self.cancel_write_calls: int = 0
        self.close_calls: int = 0

    def read(self, size: int) -> bytes:
        """Block until released when the test needs an in-flight read."""
        del size
        if self.block_reads:
            self.read_entered.set()
            self.read_release.wait(2)
        return b""

    def write(self, data: bytes) -> int:
        """Accept bytes without a physical device."""
        return len(data)

    def cancel_read(self) -> None:
        """Count cancellation and optionally raise a scripted failure."""
        self.cancel_read_calls += 1
        if self.cancel_error is not None:
            raise self.cancel_error

    def cancel_write(self) -> None:
        """Count cancellation and optionally raise a scripted failure."""
        self.cancel_write_calls += 1
        if self.cancel_error is not None:
            raise self.cancel_error

    def close(self) -> None:
        """Count close calls; pyserial frees the handle but keeps the object."""
        self.close_calls += 1


__all__ = ["FakeSerial"]
