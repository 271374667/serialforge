"""Bounded synthetic mixed protocol, intentionally outside the library."""

from __future__ import annotations

import time
from collections.abc import Callable

from serialforge.advanced import FramingConfig
from serialforge.errors import RecoverableFramingError


class MixedFramer:
    """Frame text lines, ! without a suffix, and @length:binary payloads."""

    def __init__(
        self, config: FramingConfig, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.config: FramingConfig = config
        self.buffer: bytearray = bytearray()
        self.started: float | None = None
        self.clock: Callable[[], float] = clock

    def reset(self) -> None:
        """Discard the incomplete frame after error or session end."""
        self.buffer.clear()
        self.started = None

    def fail(self, message: str) -> None:
        """Report the original discarded bytes after resetting state."""
        raw = bytes(self.buffer)
        self.reset()
        raise RecoverableFramingError(message, raw)

    def feed(self, data: bytes) -> list[bytes]:
        """Extract lengths before interpreting any newline inside payloads."""
        self.flush()
        self.buffer.extend(data)
        if self.buffer and self.started is None:
            self.started = self.clock()
        if len(self.buffer) > self.config.max_buffer_bytes:
            self.fail("mixed buffer limit")
        frames: list[bytes] = []
        while self.buffer:
            if self.buffer[0] in (10, 13):
                del self.buffer[0]
                continue
            if self.buffer[0] == ord("!"):
                end = 1
            elif self.buffer[0] == ord("@"):
                colon = self.buffer.find(b":")
                if colon < 0:
                    break
                try:
                    size = int(self.buffer[1:colon])
                except ValueError:
                    self.fail("invalid length")
                    return []
                end = colon + 1 + size
                if size < 0 or end > self.config.max_frame_length:
                    self.fail("mixed frame limit")
                if len(self.buffer) < end:
                    break
            else:
                newline = self.buffer.find(b"\n")
                if newline < 0:
                    break
                end = newline
                frame = bytes(self.buffer[:end]).removesuffix(b"\r")
                del self.buffer[:newline + 1]
                frames.append(frame)
                continue
            frames.append(bytes(self.buffer[:end]))
            del self.buffer[:end]
            self.started = self.clock() if self.buffer else None
        if not self.buffer:
            self.started = None
        return frames

    def flush(self) -> list[bytes]:
        """Fail an incomplete frame after a fixed synthetic 100 ms budget."""
        if self.started is not None and self.clock() - self.started >= 0.1:
            self.fail("mixed partial frame timeout")
        return []
