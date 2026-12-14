"""pyserial-backed port backend and byte transport."""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import Any, cast

import serial
from loguru import logger
from serial.tools import list_ports

from serialforge.protocols import TransportProtocol
from serialforge.settings import LOG_ENABLED


class SerialTransport:
    """Provide the replaceable backend and one opened serial connection.

    Reads and writes are counted while they are inside pyserial so that
    ``cancel_read`` and ``cancel_write`` only touch a driver operation that is
    actually pending. Windows pyserial 3.5 assumes an overlapped structure is
    present whenever cancellation is requested; after a completed read or a
    closed handle that assumption is false.
    """

    _serial: serial.Serial | None

    def __init__(self, connection: serial.Serial | None = None) -> None:
        """Create a backend or wrap an already opened connection."""
        self._serial = connection
        self._io_lock: threading.Lock = threading.Lock()
        self._reads_in_flight: int = 0
        self._writes_in_flight: int = 0

    def list_ports(self) -> Sequence[Any]:
        """Return pyserial port descriptors."""
        return tuple(list_ports.comports())

    def open(
        self, port: str, params: Mapping[str, object]
    ) -> TransportProtocol:
        """Open ``port`` with a mapping of pyserial keyword arguments."""
        values = dict(params)
        values["port"] = port
        return SerialTransport(serial.Serial(**values))

    def read(self, size: int, timeout_s: float) -> bytes:
        """Read up to ``size`` bytes with a bounded timeout."""
        with self._io_lock:
            connection = self._require_connection()
            self._reads_in_flight += 1
        try:
            connection.timeout = timeout_s
            return bytes(connection.read(size))
        finally:
            with self._io_lock:
                self._reads_in_flight -= 1

    def write(self, data: bytes) -> int:
        """Write bytes and return the accepted byte count."""
        with self._io_lock:
            connection = self._require_connection()
            self._writes_in_flight += 1
        try:
            try:
                return cast(int, connection.write(data))
            except serial.SerialTimeoutException as exc:
                raise TimeoutError(
                    "serial driver write timeout; "
                    "accepted byte count is unknown"
                ) from exc
        finally:
            with self._io_lock:
                self._writes_in_flight -= 1

    def close(self) -> None:
        """Close the connection once and forget the handle when it succeeds."""
        with self._io_lock:
            connection = self._serial
            if connection is None:
                return
            connection.close()
            self._serial = None

    def cancel_read(self) -> None:
        """Interrupt a read that is currently inside pyserial, if any."""
        with self._io_lock:
            connection = self._serial
            if (
                connection is None
                or self._reads_in_flight <= 0
                or not hasattr(connection, "cancel_read")
            ):
                return
            try:
                connection.cancel_read()
            except TypeError:
                # serialwin32 calls ctypes.byref() on a latest completed or
                # closed overlapped structure; there is nothing left to cancel.
                self._log_no_pending_io("read")

    def cancel_write(self) -> None:
        """Interrupt a write that is currently inside pyserial, if any."""
        with self._io_lock:
            connection = self._serial
            if (
                connection is None
                or self._writes_in_flight <= 0
                or not hasattr(connection, "cancel_write")
            ):
                return
            try:
                connection.cancel_write()
            except TypeError:
                self._log_no_pending_io("write")

    def reset_input_buffer(self) -> None:
        """Discard queued input after an exclusive command timeout."""
        self._require_connection().reset_input_buffer()

    def reset_output_buffer(self) -> None:
        """Discard queued output from interrupted normal business."""
        self._require_connection().reset_output_buffer()

    def configure(self, params: Mapping[str, object]) -> None:
        """Apply a model's serial settings without reopening its port."""
        self._require_connection().apply_settings(dict(params))

    def set_baudrate(self, baudrate: int) -> None:
        """Reconfigure the open handle without closing the port."""
        self._require_connection().baudrate = baudrate

    def set_buffer_size(self, rx_size: int) -> None:
        """Request a driver receive buffer size."""
        connection = self._require_connection()
        setter = getattr(connection, "set_buffer_size", None)
        if setter is not None:
            setter(rx_size=rx_size)

    def set_control_lines(
        self, *, dtr: bool | None = None, rts: bool | None = None
    ) -> None:
        """Set DTR/RTS only when the caller explicitly supplied them."""
        connection = self._require_connection()
        if dtr is not None:
            connection.dtr = dtr
        if rts is not None:
            connection.rts = rts

    def _require_connection(self) -> serial.Serial:
        """Return the wrapped connection or fail before touching pyserial."""
        if self._serial is None:
            raise RuntimeError("serial transport is not open")
        return self._serial

    @staticmethod
    def _log_no_pending_io(direction: str) -> None:
        """Record a benign cancellation race without raising at shutdown."""
        if LOG_ENABLED:
            logger.debug(
                "no pending overlapped {} I/O to cancel; handle already "
                "completed or closed",
                direction,
            )


__all__ = ["SerialTransport"]
