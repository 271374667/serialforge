"""Incremental byte framing for text and binary serial protocols."""

from __future__ import annotations

import time
from collections.abc import Callable

from serialforge.advanced import FramingConfig
from serialforge.byte_framer import ByteFramer
from serialforge.enums import FramingMode
from serialforge.errors import FramingError, RecoverableFramingError


class FrameSplitter:
    """Split arbitrary byte chunks into complete frames without decoding."""

    _config: FramingConfig
    _buffer: bytearray
    _last_byte_at: float | None

    def __init__(
        self,
        config: FramingConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create a splitter with bounded buffering."""
        self._config = config or FramingConfig()
        self._buffer = bytearray()
        self._last_byte_at = None
        self._clock: Callable[[], float] = clock
        self._plugin: ByteFramer | None = None
        if self._config.factory is not None:
            try:
                self._plugin = self._config.factory(self._config)
            except Exception as exc:
                raise FramingError(f"framer factory failed: {exc}") from exc

    def reset(self) -> None:
        """Discard all state before reusing a splitter at a boundary."""
        self._buffer.clear()
        self._last_byte_at = None
        if self._plugin is not None:
            self._plugin.reset()

    def plugin_frames(self, data: bytes | None) -> list[bytes]:
        """Validate plugin output and preserve recoverable error semantics."""
        assert self._plugin is not None
        try:
            frames = (
                self._plugin.flush()
                if data is None
                else self._plugin.feed(data)
            )
            if not isinstance(frames, list):
                raise TypeError("framer must return list[bytes]")
            total = 0
            for frame in frames:
                if not isinstance(frame, bytes):
                    raise TypeError("framer emitted a non-bytes frame")
                self.limit_frame(frame)
                total += max(1, len(frame))
                if total > self._config.max_buffer_bytes:
                    raise FramingError(
                        "framer output exceeded max_buffer_bytes"
                    )
            return frames
        except RecoverableFramingError:
            raise
        except Exception as exc:
            raise FramingError(f"framer plugin failed: {exc}") from exc

    def feed(self, data: bytes) -> list[bytes]:
        """Append bytes and return every complete frame now available."""
        if self._plugin is not None:
            if len(data) > self._config.max_buffer_bytes:
                self.reset()
                raise FramingError("framer input exceeded max_buffer_bytes")
            return self.plugin_frames(data)
        if data:
            self._buffer.extend(data)
            self._last_byte_at = self._clock()
        if len(self._buffer) > self._config.max_buffer_bytes:
            self._resynchronise()
            raise FramingError("receive buffer exceeded max_buffer_bytes")
        if self._config.mode is FramingMode.LINE:
            return self.split_terminator(self._config.terminator)
        if self._config.mode is FramingMode.DELIMITED:
            return self.split_delimited()
        if self._config.mode is FramingMode.LENGTH_PREFIX:
            return self.split_length_prefix()
        return self.split_silence_gap()

    def flush(self, *, now: float | None = None) -> list[bytes]:
        """Emit a silence-gap frame after the configured idle period."""
        if self._plugin is not None:
            return self.plugin_frames(None)
        if self._config.mode is not FramingMode.SILENCE_GAP:
            return []
        if not self._buffer or self._last_byte_at is None:
            return []
        current = self._clock() if now is None else now
        gap = self._config.silence_gap_s
        # FramingConfig validates SILENCE_GAP at construction.
        assert gap is not None
        if current - self._last_byte_at < gap:
            return []
        frame = bytes(self._buffer)
        self._buffer.clear()
        return [self.limit_frame(frame)]

    def periodic_flush_interval_s(self) -> float | None:
        """Return the maximum idle delay before flush must run, if any."""
        if self._plugin is not None or (
            self._config.mode is FramingMode.SILENCE_GAP
        ):
            return 0.05
        return None

    def split_terminator(self, terminator: bytes) -> list[bytes]:
        """Split line-style frames, preserving no terminator bytes."""
        frames: list[bytes] = []
        consumed = 0
        while terminator:
            index = self._buffer.find(terminator, consumed)
            if index < 0:
                break
            frame = bytes(self._buffer[consumed:index])
            frames.append(self.limit_frame(frame))
            consumed = index + len(terminator)
        if consumed:
            del self._buffer[:consumed]
        return frames

    def split_delimited(self) -> list[bytes]:
        """Split frames enclosed by start and end markers."""
        start = self._config.start_marker
        end = self._config.end_marker
        frames: list[bytes] = []
        consumed = 0
        while start and end:
            begin = self._buffer.find(start, consumed)
            if begin < 0:
                if consumed:
                    del self._buffer[:consumed]
                self._resynchronise()
                return frames
            finish = self._buffer.find(end, begin + len(start))
            if finish < 0:
                if begin:
                    del self._buffer[:begin]
                return frames
            stop = finish + len(end)
            frame = bytes(self._buffer[begin:stop])
            frames.append(self.limit_frame(frame))
            consumed = stop
        if consumed:
            del self._buffer[:consumed]
        return frames

    def split_length_prefix(self) -> list[bytes]:
        """Split frames whose length is encoded in the header."""
        offset = self._config.length_offset
        width = self._config.length_size
        header_length = offset + width
        frames: list[bytes] = []
        consumed = 0
        while len(self._buffer) - consumed >= header_length:
            length_start = consumed + offset
            length_end = length_start + width
            payload_length = int.from_bytes(
                self._buffer[length_start:length_end],
                "little" if self._config.byteorder == "little" else "big",
            )
            frame_length = header_length + payload_length
            if frame_length > self._config.max_frame_length:
                if consumed:
                    del self._buffer[:consumed]
                self._resynchronise()
                raise FramingError("frame exceeded max_frame_length")
            if len(self._buffer) - consumed < frame_length:
                break
            frame = bytes(self._buffer[consumed : consumed + frame_length])
            frames.append(self.limit_frame(frame))
            consumed += frame_length
        if consumed:
            del self._buffer[:consumed]
        return frames

    def split_silence_gap(self) -> list[bytes]:
        """Return no frames until ``flush`` observes a gap."""
        return []

    def limit_frame(self, frame: bytes) -> bytes:
        """Validate one frame against the configured maximum."""
        if len(frame) > self._config.max_frame_length:
            raise FramingError("frame exceeded max_frame_length")
        return frame

    def _resynchronise(self) -> None:
        """Drop bounded garbage while retaining possible marker prefixes."""
        limit = self._config.max_frame_length
        if len(self._buffer) > limit:
            del self._buffer[:-limit]


__all__ = ["FrameSplitter"]
