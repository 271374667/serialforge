"""Exercise model registration and discovery with deterministic serial ports."""

from collections.abc import Iterator
from dataclasses import replace
import json
from pathlib import Path
import threading
import time

import pytest

from serialforge import DeviceInfo, DeviceModel, SerialForge, ScanMode
from serialforge.advanced import SerialConfig, RuntimeConfig, DeviceFinder
from serialforge.discovery.baud_cache import BaudCache
from serialforge.transport import PortRegistry
from serialforge.qt_core import Qt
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


def test_same_port_falls_through_models_with_one_handle(forge: SerialForge) -> None:
    a = forge.add_device(make_model("a"))
    b = forge.add_device(make_model("b", "B?", "B"))
    backend = FakeBackend([SimulatedDevice(None, None, port="PAIR", baudrate=9600,
                           responses={b"A?\r\n": b"WRONG\r\n", b"B?\r\n": b"B\r\n"})])
    with use_fake_backend(backend):
        found = forge.scan_sync()
    assert [item.model_name for item in found] == ["b"]
    assert len(backend.transports) == 1 and backend.transports[0].closed
    assert a.sealed and b.sealed and forge.model_name is None
    assert not PortRegistry.is_owned("PAIR")


def test_ports_probe_in_parallel_and_report_model_progress(forge: SerialForge) -> None:
    a = make_model("a")
    b = make_model("b", "B?", "B")
    barrier = threading.Barrier(2)

    def answer(data: bytes) -> bytes:
        if data == b"A?\r\n":
            barrier.wait(timeout=2)
            return b"A\r\n"
        return b""

    backend = FakeBackend([SimulatedDevice(None, None, port=port, baudrate=9600,
                           script=answer) for port in ("ONE", "TWO")])
    progress: list[tuple[str, str, int]] = []
    with use_fake_backend(backend):
        finder = DeviceFinder(models={"a": a.profile, "b": b.profile})
        finder.model_probe_progress.connect(lambda p, m, r: progress.append((p, m, r)), Qt.ConnectionType.DirectConnection)
        found = finder.find()
    assert {item.port for item in found} == {"ONE", "TWO"}
    assert set(progress) == {("ONE", "a", 9600), ("TWO", "a", 9600)}


def test_model_and_total_deadlines_limit_new_attempts(forge: SerialForge) -> None:
    # Nonmatching active bytes force the probe to wait for its deadline.
    a = make_model("a")
    b = make_model("b", "B?", "B")
    backend = FakeBackend([SimulatedDevice(None, None, port="BUDGET", baudrate=9600,
                           responses={b"A?\r\n": b"WRONG\r\n", b"B?\r\n": b"B\r\n"})])
    with use_fake_backend(backend):
        finder = DeviceFinder(models={"a": a.profile, "b": b.profile},
                              runtime=RuntimeConfig(probe_model_timeout_s=0.08, probe_total_timeout_s=1))
        started = time.monotonic()
        assert finder.find()[0].model_name == "b"
        assert time.monotonic() - started < 0.5
        finder = DeviceFinder(models={"a": a.profile, "b": b.profile},
                              runtime=RuntimeConfig(probe_model_timeout_s=1, probe_total_timeout_s=0.08))
        assert finder.find() == []
        assert backend.transports[-1].write_count == 1
    assert all(handle.closed for handle in backend.transports)


def test_first_match_and_cancel_release_all_port_leases(forge: SerialForge) -> None:
    forge.add_device(make_model("a"))
    backend = FakeBackend([SimulatedDevice(None, None, port=port, baudrate=9600,
                           responses={b"A?\r\n": b"A\r\n"} if port == "FAST" else {})
                           for port in ("FAST", "SILENT")])
    with use_fake_backend(backend):
        assert len(forge.scan_sync(mode=ScanMode.FIRST_MATCH)) == 1
    assert all(handle.closed for handle in backend.transports)
    assert not any(PortRegistry.is_owned(p) for p in ("FAST", "SILENT"))


def test_vid_pid_priority_and_explicit_port_override(forge: SerialForge) -> None:
    forge.add_device("a", profile=replace(make_model("a").profile, vid_pid=((1, 1),)))
    forge.add_device("b", profile=replace(make_model("b", "B?", "B").profile, vid_pid=((2, 2),)))
    backend = FakeBackend([SimulatedDevice(2, 2, port="USB", baudrate=9600,
                           responses={b"A?\r\n": b"A\r\n", b"B?\r\n": b"B\r\n"})])
    with use_fake_backend(backend):
        assert forge.scan_sync()[0].model_name == "b"
        assert backend.transports[-1].write_count == 1
        assert forge.scan_sync(model="a") == []
        assert forge.scan_sync(model="a", port="USB")[0].model_name == "a"


def test_model_cache_isolation_and_legacy_fallback(tmp_path: Path) -> None:
    path = tmp_path / "baud.json"
    bare = DeviceInfo("CACHE")
    path.write_text(json.dumps({BaudCache.key(bare): 4800}), encoding="utf-8")
    cache = BaudCache(path)
    a, b = replace(bare, model_name="a"), replace(bare, model_name="b")
    assert cache.get(a) == 4800
    cache.remember(a, 9600)
    assert cache.get(a) == 9600 and cache.get(b) == 4800
    assert "a|port:CACHE" in json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("seconds", [0, -1, float("nan"), float("inf"), True])
def test_invalid_model_budget_fails(seconds: float) -> None:
    with pytest.raises(ConfigError):
        RuntimeConfig(probe_model_timeout_s=seconds)


@pytest.mark.parametrize("path", ["automatic", "named", "list", "unprobed", "async"])
def test_connection_paths_resolve_and_activate_matching_model(forge: SerialForge, path: str) -> None:
    forge.add_device(make_model("a"))
    b = forge.add_device(make_model("b", "B?", "B"))
    read = b.add("READ?", "VALUE")
    b.set_init_sequence([read])
    backend = FakeBackend([SimulatedDevice(None, None, port="CONNECT", baudrate=9600,
                           responses={b"B?\r\n": b"B\r\n", b"READ?\r\n": b"VALUE\r\n"})])
    with use_fake_backend(backend):
        if path == "automatic":
            forge.connect_sync()
        elif path == "named":
            forge.connect_sync(model="b")
        elif path == "list":
            forge.connect_sync(forge.scan_sync())
        elif path == "unprobed":
            forge.connect_sync(forge.list_devices())
        else:
            call = forge.connect_async(model="b")
            assert call._done_event.wait(3)
            assert call.result().model_name == "b"
        assert forge.model_name == "b"
        assert forge.send_sync(read).spec is read
        assert backend.transports[-1].write_count == 2  # init + explicit read


def test_connect_selection_errors_are_synchronous(forge: SerialForge) -> None:
    forge.add_device(make_model("a"))
    with pytest.raises(ConfigError):
        forge.connect_sync(DeviceInfo("X"), model="a")
    with pytest.raises(ConfigError):
        forge.connect_async(DeviceInfo("X"), model="a")
    with pytest.raises(ConfigError):
        forge.connect_sync(model="unknown")
    with pytest.raises(ConfigError):
        forge.connect_sync(DeviceInfo("X", model_name="unknown"))
