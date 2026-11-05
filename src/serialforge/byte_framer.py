"""Public contract for bounded, application-owned incremental byte framing."""

from __future__ import annotations

from typing import Protocol


class ByteFramer(Protocol):
    """Parse bytes on one background reader or probe attempt.

    A FramingConfig factory must create a fresh instance for every invocation.
    Implementations enforce the supplied buffer/frame limits, check partial
    frame deadlines in flush, and never perform I/O, wait or call GUI code.
    RecoverableFramingError means the implementation has resynchronised;
    other exceptions end this transport session. Empty frames are valid.
    """

    def feed(self, data: bytes) -> list[bytes]:
        """Consume a bounded chunk and return zero or more complete frames."""

    def flush(self) -> list[bytes]:
        """Check idle deadlines even when no new bytes arrived."""

    def reset(self) -> None:
        """Discard partial state at a session boundary."""
