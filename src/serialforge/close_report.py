"""Immutable facts retained after a bounded shutdown attempt."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from serialforge.message import Message


@dataclass(frozen=True)
class CloseReport:
    """Report actual resource release and per-step cleanup terminal results.

    released=False retains the worker and port lease for eventual reclamation.
    A released port may still have cleanup failures; consult cleanup_results.
    """

    released: bool
    cleanup_results: tuple[Message[Any], ...] = ()
    error_message: str = ""
