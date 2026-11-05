"""Bound a caller-provided cleanup batch and total resource shutdown."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, cast

from serialforge.byte_request import ByteRequest
from serialforge.errors import ConfigError


@dataclass(frozen=True)
class ClosePlan:
    """Describe exact cleanup bytes and shared shutdown budgets.

    Args:
        cleanup: Immutable ordered bytes/ByteRequest batch, never replayed.
        timeout_s: Total seconds for cancellation, cleanup and resource release.
        cleanup_timeout_s: Shared cleanup budget within the total deadline.
    """

    cleanup: tuple[bytes | ByteRequest[Any], ...] = ()
    timeout_s: float = 5.0
    cleanup_timeout_s: float = 1.0

    def __post_init__(self) -> None:
        """Validate finite budgets and retain an immutable batch snapshot."""
        if (
            type(self.timeout_s) not in (int, float)
            or not math.isfinite(self.timeout_s)
            or self.timeout_s <= 0
        ):
            raise ConfigError("close timeout_s must be finite positive seconds")
        if (
            type(self.cleanup_timeout_s) not in (int, float)
            or not math.isfinite(self.cleanup_timeout_s)
            or self.cleanup_timeout_s < 0
        ):
            raise ConfigError(
                "cleanup_timeout_s must be finite nonnegative seconds"
            )
        items = cast(tuple[object, ...], self.cleanup)
        if any(not isinstance(item, (bytes, ByteRequest)) for item in items):
            raise ConfigError("cleanup accepts bytes or ByteRequest only")
        if len(self.cleanup) > 256:
            raise ConfigError("cleanup batch exceeds 256 steps")
        if self.cleanup and self.cleanup_timeout_s == 0:
            raise ConfigError("cleanup requires a positive shared budget")
        object.__setattr__(self, "cleanup", tuple(self.cleanup))
