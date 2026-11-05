"""Immutable per-call rules for an exclusive binary transaction."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from serialforge.errors import ConfigError

T = TypeVar("T")

# One frozen request holds independent limits; exact int checks reject bools.
# pylint: disable=too-many-instance-attributes,unidiomatic-typecheck


@dataclass(frozen=True, eq=False)
class ByteRequest(Generic[T]):
    """Match complete bytes without registering or modifying a device model.

    Args:
        request: Exact wire bytes, including any application terminator.
        accept: Bounded frame predicate; unrelated frames remain observable.
        parser: Optional bounded parser; omitted returns the original bytes.
        response_timeout_s: Total protocol budget after full driver acceptance.
        silence_s: Idle seconds since the last matching frame, or None.
        count: Positive number of matches required for completion, or None.
        until: Completion predicate over the collected original frames.
        queue_timeout_s: Independent queue budget, or None for the call limit.
        max_frames: Maximum collected frame count.
        max_response_bytes: Maximum collected bytes including empty-frame cost.

    Note:
        With no count/until, matching silence is complete success. With an
        explicit target, silence before that target is partial failure.
        Rules run on the receive thread and must never wait or perform I/O.
    """

    request: bytes
    accept: Callable[[bytes], bool]
    parser: Callable[[bytes], T] | None = None
    response_timeout_s: float = 4.0
    silence_s: float | None = 0.3
    count: int | None = None
    until: Callable[[tuple[bytes, ...]], bool] | None = None
    queue_timeout_s: float | None = None
    max_frames: int = 256
    max_response_bytes: int = 262144

    def __post_init__(self) -> None:
        """Validate finite budgets and bounded collection before submission."""
        if not isinstance(self.request, bytes) or not callable(self.accept):
            raise ConfigError(
                "ByteRequest requires bytes and an accept predicate"
            )
        if self.parser is not None and not callable(self.parser):
            raise ConfigError("parser must be callable")
        if self.until is not None and not callable(self.until):
            raise ConfigError("until must be callable")
        for value in (
            self.response_timeout_s,
            self.silence_s,
            self.queue_timeout_s,
        ):
            if value is not None and (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ConfigError(
                    "byte budgets must be finite positive seconds"
                )
        if self.count is not None and (
            type(self.count) is not int or self.count <= 0
        ):
            raise ConfigError("count must be a positive integer")
        if any(
            type(limit) is not int or limit <= 0
            for limit in (self.max_frames, self.max_response_bytes)
        ):
            raise ConfigError("byte response limits must be positive")
        if self.silence_s is None and self.count is None and self.until is None:
            raise ConfigError("ByteRequest requires a completion condition")
