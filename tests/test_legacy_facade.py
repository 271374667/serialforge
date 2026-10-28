"""Keep transitional SerialHandler consumers on the single-profile path."""

import pytest

from serialforge import DeviceProfile, SerialHandler, Spec
from serialforge.advanced import SerialConfig
from serialforge.errors import CommandError
from tests.support import FakeBackend, SimulatedDevice, use_fake_backend


def test_legacy_profile_register_send_unregister_remains_usable() -> None:
    probe = Spec("ID?", "LEGACY")
    read = Spec("READ?", "VALUE")
    profile = DeviceProfile(
        baudrates=[9600], probe=probe, serial=SerialConfig(settle_time_s=0)
    )
    handler = SerialHandler(profile, application="core")
    handler.register(read)
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="LEGACY",
                baudrate=9600,
                responses={
                    b"ID?\r\n": b"LEGACY\r\n",
                    b"READ?\r\n": b"VALUE\r\n",
                },
            )
        ]
    )
    assert not hasattr(handler, "add_device")
    with use_fake_backend(backend):
        try:
            found = handler.scan_sync()
            assert found and found[0].model_name is None
            handler.connect_sync(found)
            assert handler.send_and_wait(read, timeout=1).spec is read
            handler.unregister(read)
            with pytest.raises(CommandError):
                handler.send(read)
        finally:
            handler.disconnect()
