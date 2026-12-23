"""QtCore serial read thread with idle-aware frame delivery."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from serialforge.advanced import FramingConfig
from serialforge.errors import FramingError, RecoverableFramingError
from serialforge.protocols import TransportProtocol

# pylint: disable=no-name-in-module
from serialforge.qt_core import QThread
from serialforge.transport import FrameSplitter

# The read loop reports frames to its owning facade through private hooks.
# pylint: disable=protected-access
# Bounded draining, idle flush and recovery each need their own stop checks;
# catch plugin exceptions at this thread boundary and report them as failures.
# pylint: disable=too-many-nested-blocks,too-many-branches,broad-exception-caught

if TYPE_CHECKING:
    from serialforge.connection.handler_core import HandlerCore


class ReadThread(QThread):
    """Read bytes independently of command writes and idle-frame delivery."""

    def __init__(
        self,
        handler: HandlerCore,
        transport: TransportProtocol,
        config: FramingConfig,
    ) -> None:
        """Bind a transport, frame boundary, and receiver."""
        super().__init__()
        self._handler: HandlerCore = handler
        self._transport: TransportProtocol = transport
        self._splitter: FrameSplitter = FrameSplitter(config)
        self._stop: threading.Event = threading.Event()
        self.failure: Exception | None = None

    def request_stop(self) -> None:
        """Wake a blocked read and request a bounded exit."""
        self._stop.set()
        self._transport.cancel_read()

    # ty: ignore[missing-override-decorator] -- Python 3.11 has no typing.override;
    # do not require a development-only backport to run the installed library.
    def run(self) -> None:
        """Read promptly and flush a silence-gap frame while idle."""
        try:
            while not self._stop.is_set():
                poll = self._handler._dispatcher.stats().poll_interval_s or 0.05
                flush_interval = self._splitter.periodic_flush_interval_s()
                timeout = (
                    poll
                    if flush_interval is None
                    else min(poll, flush_interval)
                )
                chunk = self._transport.read(1, timeout)
                if chunk:
                    self._handler.raw_received.emit(chunk)
                if self._stop.is_set():
                    break
                if chunk:
                    parts = [chunk]
                    # A continuous device must not starve cancellation/flush.
                    for _ in range(15):
                        if self._stop.is_set():
                            break
                        extra = self._transport.read(4096, 0.0)
                        if not extra:
                            break
                        self._handler.raw_received.emit(extra)
                        parts.append(extra)
                    try:
                        for frame in self._splitter.feed(b"".join(parts)):
                            if not self._stop.is_set():
                                self._handler._receive_frame(frame)
                    except RecoverableFramingError as exc:
                        self._handler._framing_failed(exc)
                try:
                    for frame in self._splitter.flush():
                        if not self._stop.is_set():
                            self._handler._receive_frame(frame)
                except RecoverableFramingError as exc:
                    self._handler._framing_failed(exc)
        except Exception as exc:
            if not self._stop.is_set():
                self.failure = (
                    exc
                    if isinstance(exc, (OSError, FramingError))
                    else FramingError(str(exc))
                )
                if isinstance(self.failure, FramingError):
                    self._handler._framing_failed(self.failure)
                self._handler.wake_worker()


__all__ = ["ReadThread"]
