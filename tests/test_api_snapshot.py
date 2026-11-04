"""Public namespace snapshot guard."""

import json
import sys
from pathlib import Path
from typing import Any

from tests.support.api_contract import public_snapshot


def _drop_overloads(snapshot: dict[str, Any]) -> None:
    """Remove overload signatures the running interpreter cannot observe."""
    for contract in snapshot["classes"].values():
        contract.pop("overloads", None)


def test_public_namespace_snapshot() -> None:
    snapshot: dict[str, Any] = json.loads(
        (Path(__file__).parent / "api_snapshot.json").read_text(
            encoding="utf-8"
        )
    )
    actual = public_snapshot()
    if sys.version_info < (3, 11):
        # Python 3.10's typing.overload keeps no registry, so overload
        # signatures are unobservable there; every other contract still
        # has to match the committed snapshot exactly.
        _drop_overloads(actual)
        _drop_overloads(snapshot)
    assert actual == snapshot
