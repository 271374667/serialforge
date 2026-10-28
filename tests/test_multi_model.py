"""Exercise model registration and discovery with deterministic serial ports."""

from collections.abc import Iterator

import pytest

from serialforge import DeviceInfo, DeviceModel, SerialForge
from serialforge.advanced import SerialConfig
from serialforge.errors import CommandError, ConfigError
from tests.support import FakeBackend, SimulatedDevice, use_fake_backend


@pytest.fixture
def forge() -> Iterator[SerialForge]:
    """Create a manager and retain its Qt application for synchronous tests."""
    manager = SerialForge(application="core")
    yield manager
    manager.disconnect()


def make_model(name: str, probe: str = "A?", pattern: str = "A") -> DeviceModel:
    """Assemble one fast deterministic model."""
    return DeviceModel(name, baudrates=[9600], probe=probe,
                       probe_pattern=pattern, serial=SerialConfig(settle_time_s=0))


def test_registration_is_ordered_and_preserves_identity(forge: SerialForge) -> None:
    first = make_model("a")
    assert forge.add_device(first) is first
    second = forge.add_device("b", baudrates=[9600], probe="B?", probe_pattern="B")
    assert forge.devices() == (first, second)
    first.add("READ?", "VALUE")
    with pytest.raises(ConfigError):
        forge.add_device(make_model("a"))
    forge.remove_device("b")
    assert forge.devices() == (first,)
    assert forge.model_name is None


def test_unregistered_and_removed_facade_apis_fail(forge: SerialForge) -> None:
    with pytest.raises(ConfigError, match="add_device before scan/connect"):
        forge.scan_sync()
    with pytest.raises(ConfigError, match="add_device before scan/connect"):
        forge.connect_sync()
    for name in ("add", "remove", "configure", "set_init_sequence"):
        assert name not in vars(SerialForge)
    with pytest.raises(TypeError):
        forge.scan_sync(baudrates=[9600])  # ty: ignore[unknown-argument]


def test_activation_installs_only_model_specs_and_init(forge: SerialForge) -> None:
    a = forge.add_device(make_model("a"))
    read_a = a.add("READ?", "VALUE")
    a.set_init_sequence([read_a])
    b = forge.add_device(make_model("b", "B?", "B"))
    read_b = b.add("READ?", "VALUE")
    backend = FakeBackend([SimulatedDevice(None, None, port="PAIR", baudrate=9600,
                           responses={b"A?\r\n": b"A\r\n", b"B?\r\n": b"B\r\n", b"READ?\r\n": b"VALUE\r\n"})])
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo("PAIR", baudrate=9600, model_name="a"))
        assert a.sealed and forge.model_name == "a"
        assert forge.send_sync(read_a).spec is read_a
        with pytest.raises(CommandError):
            forge.send_sync(read_b)
        forge.connect_sync(DeviceInfo("PAIR", baudrate=9600, model_name="b"))
        assert forge.send_sync(read_b).spec is read_b
        with pytest.raises(CommandError):
            forge.send_sync(read_a)
        forge.disconnect()
        assert forge.model_name == "b"
        with pytest.raises(ConfigError):
            forge.remove_device("b")
        forge.remove_device("a")
        assert a.sealed
