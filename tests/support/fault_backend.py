"""Own fault-injected handles and controllable late opens."""

from __future__ import annotations

import threading
from collections.abc import Mapping

from serialforge.protocols import TransportProtocol
from tests.support.fake_backend import FakeBackend
from tests.support.fault_transport import FaultTransport
from tests.support.simulated_device import SimulatedDevice


class FaultBackend(FakeBackend):
    """Create cancellable fault transports with observable open attempts."""

    def __init__(self, device: SimulatedDevice) -> None:
        super().__init__([device])
        self.device: SimulatedDevice = device
        self.attempts: list[str] = []
        self.handles: list[FaultTransport] = []
        self.block_open_from: int = 10000
        self.reject_open_from: int = 10000
        self.open_entered: threading.Event = threading.Event()
        self.open_release: threading.Event = threading.Event()

    # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
    def open(
        self, port: str, params: Mapping[str, object]
    ) -> TransportProtocol:
        """Hold selected attempts until the test permits a late handle."""
        self.attempts.append(port)
        if len(self.attempts) >= self.reject_open_from:
            raise OSError("injected open failure")
        if len(self.attempts) >= self.block_open_from:
            self.open_entered.set()
            self.open_release.wait(5)
        rate = params["baudrate"]
        assert isinstance(rate, int)
        transport = FaultTransport(self.device, rate)
        self.handles.append(transport)
        self.transports.append(transport)
        return transport
