"""Explicit, application-selected connection recovery boundaries."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from serialforge.errors import ConfigError

# bool is deliberately rejected as an attempt count.
# pylint: disable=unidiomatic-typecheck


@dataclass(frozen=True)
class RecoveryPolicy:
    """Control recovery without imposing device-specific reset semantics.

    Args:
        enabled: False ends the session on unexpected transport loss.
        mode: original_port never searches other ports; identity uses discovery.
        total_timeout_s: Recovery window from first loss, or None.
        max_attempts: Maximum reopen attempts, or None for the runtime limit.
        verify_identity: Validate the configured probe before becoming ready.
        run_init: Run the model initialization sequence after recovery.
    """

    enabled: bool = True
    mode: Literal["original_port", "identity"] = "identity"
    total_timeout_s: float | None = None
    max_attempts: int | None = None
    verify_identity: bool = True
    run_init: bool = True

    def __post_init__(self) -> None:
        """Reject invalid recovery boundaries."""
        if self.mode not in ("original_port", "identity"):
            raise ConfigError("invalid recovery mode")
        if self.total_timeout_s is not None and (
            type(self.total_timeout_s) not in (int, float)
            or not math.isfinite(self.total_timeout_s)
            or self.total_timeout_s <= 0
        ):
            raise ConfigError("recovery window must be finite positive seconds")
        if self.max_attempts is not None and (
            type(self.max_attempts) is not int or self.max_attempts <= 0
        ):
            raise ConfigError(
                "recovery max_attempts must be a positive integer"
            )
