"""Validate model assembly, transactionality and declaration identity."""

import threading

import pytest

from serialforge import DeviceModel, ResponseMode, Spec
from serialforge.errors import CommandError, ConfigError


def model(name: str = "pump") -> DeviceModel:
    """Create a model without acquiring serial or Qt resources."""
    return DeviceModel(
        name, baudrates=[9600], probe="ID?", probe_pattern="PUMP"
    )


def test_model_preserves_identity_and_snapshots() -> None:
    device = model()
    spec = Spec("READ?", r"(?P<value>\d+)", int, name="read")
    assert device.add(spec) is spec
    snapshot = device.commands
    event = device.add(pattern="ALARM", name="alarm")
    no_reply = device.add("RESET", mode=ResponseMode.NO_REPLY)
    assert device.commands == (spec, no_reply)
    assert snapshot == (spec,)
    assert device.events == (event,)
    assert device.get("read") is spec
    with pytest.raises(AttributeError):
        device.name = "other"  # ty: ignore[invalid-assignment]
    assert model() is not device


def test_model_conflicts_and_init_changes_are_atomic() -> None:
    device = model()
    read = device.add("READ?", "VALUE")
    device.set_init_sequence([read])
    with pytest.raises(CommandError):
        device.add("READ?", "OTHER")
    with pytest.raises(CommandError):
        device.set_init_sequence(["UNKNOWN"])
    with pytest.raises(CommandError):
        device.remove(read)
    assert device.commands == (read,)
    assert device.init_sequence == (read,)
    event = device.add(pattern="ALARM")
    with pytest.raises(CommandError):
        device.add(pattern="ALARM")
    assert device.events == (event,)
    device.set_init_sequence([])
    device.remove(read)
    assert not device.commands


def test_model_sealing_and_thread_guard() -> None:
    device = model()
    errors: list[Exception] = []

    def change() -> None:
        try:
            device.add("READ?", "VALUE")
        except ConfigError as exc:
            errors.append(exc)

    worker = threading.Thread(target=change)
    worker.start()
    worker.join()
    assert len(errors) == 1
    device._seal()
    with pytest.raises(ConfigError, match="sealed"):
        device.add("READ?", "VALUE")
    with pytest.raises(ConfigError):
        device.set_init_sequence([])


@pytest.mark.parametrize("name", ["", " "])
def test_empty_names_fail(name: str) -> None:
    with pytest.raises(ConfigError):
        model(name)


def test_profile_and_probe_options_are_exclusive() -> None:
    original = model()
    assert (
        DeviceModel("other", profile=original.profile).profile
        is original.profile
    )
    with pytest.raises(ConfigError):
        # ty: ignore[no-matching-overload] -- Exercise forbidden field mixing.
        DeviceModel("other", profile=original.profile, baudrates=[9600])
    with pytest.raises(ConfigError):
        # ty: ignore[no-matching-overload] -- Object probes reject text options.
        DeviceModel(
            "other",
            baudrates=[9600],
            probe=Spec("ID?", "PUMP"),
            probe_timeout_s=1,
        )
