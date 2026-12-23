"""Runtime shims for the oldest Python version supported by the library.

The library keeps its runtime free of backport dependencies, so the Python
3.10 equivalents of ``enum.StrEnum`` and ``typing.Self`` live here instead of
importing ``typing_extensions`` at runtime.  Static checkers still see the
``typing_extensions.Self`` name on 3.10, and 3.11+ re-exports the standard
library objects unchanged.
"""

from __future__ import annotations

import sys
import weakref
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, TypeVar

__all__ = ["Self", "StrEnum", "weak_callback"]

if sys.version_info >= (3, 11):
    from enum import StrEnum
    from typing import Self
else:
    if TYPE_CHECKING:
        from typing_extensions import Self
    else:
        Self = TypeVar("Self")

    class StrEnum(str, Enum):
        """Reproduce Python 3.11 ``enum.StrEnum`` semantics on 3.10."""

        @staticmethod
        # ty: ignore[missing-override-decorator] -- 3.10 has no typing.override.
        def _generate_next_value_(
            name: str, start: int, count: int, last_values: list[object]
        ) -> str:
            return name.lower()

        # ty: ignore[missing-override-decorator] -- 3.10 has no typing.override.
        def __str__(self) -> str:
            return str(self.value)

        # ty: ignore[missing-override-decorator] -- 3.10 has no typing.override.
        def __format__(self, format_spec: str) -> str:
            return str.__format__(str(self), format_spec)


def weak_callback(method: Callable[[], None]) -> Callable[[], None]:
    """Wrap a bound no-argument method with a weak object reference.

    Qt signals hold callables strongly; using this wrapper keeps long-lived
    application hooks from pinning transient handlers, loggers or facades.
    """
    reference = weakref.WeakMethod(method)

    def invoke() -> None:
        target = reference()
        if target is not None:
            target()

    return invoke
