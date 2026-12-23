"""Mutable state for one queued or in-flight command invocation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from serialforge.advanced import CommandTicket
from serialforge.byte_request import ByteRequest
from serialforge.enums import CommandPriority, CompletionReason, SendRoute
from serialforge.models import CommandSpec


# One invocation needs these independent timing and result fields.
# pylint: disable=too-many-instance-attributes
@dataclass(eq=False)
class PendingCommand:
    """Keep per-invocation state while retaining the registered spec object."""

    ticket: CommandTicket
    spec: CommandSpec | None
    route: SendRoute
    params: Mapping[str, object]
    sent: bytes
    priority: CommandPriority
    sequence: int
    queued_at: float
    started_at: float | None = None
    first_frame_at: float | None = None
    last_frame_at: float | None = None
    timeout_s: float = 1.0
    raw_frames: list[bytes] = field(default_factory=list)
    raw_bytes: int = 0
    values: list[Any] = field(default_factory=list)
    finished: bool = False
    accepted: bytes = b""
    byte_request: ByteRequest[Any] | None = None
    protocol_started_at: float | None = None
    completion_due: CompletionReason | None = None
    internal: bool = False

    @property
    def terminal(self) -> bool:
        """Read completion that another thread may change during driver I/O."""
        return self.finished


__all__ = ["PendingCommand"]
