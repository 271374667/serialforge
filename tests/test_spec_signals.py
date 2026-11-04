"""Exercise declaration-owned Qt subscriptions through actual simulated I/O."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from serialforge import (
    CommandStatus,
    DeviceInfo,
    Message,
    MessageCategory,
    ResponseMode,
    SerialForge,
    Spec,
)
from serialforge.advanced import (
    MultiCompletion,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.enums import ConnectionState
from serialforge.errors import CommandError, ConfigError
from serialforge.qt_core import QCoreApplication, QObject, Qt, QThread, Slot
from tests.support import FakeBackend, SimulatedDevice, use_fake_backend

_APP: QCoreApplication | None = None
_PROBE = Spec("Probe", "READY")


def app() -> QCoreApplication:
    """Keep a QtCore application alive across test cases."""
    global _APP
    _APP = QCoreApplication.instance() or QCoreApplication([])
    return _APP


def wait(
    predicate: Callable[[], bool], *, pump: bool = True, timeout: float = 2
) -> None:
    """Wait for background I/O, optionally withholding main-thread delivery."""
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        if pump:
            app().processEvents()
        time.sleep(0.002)
    assert predicate()


def connect(forge: SerialForge, port: str = "ONE") -> None:
    """Open a known target without running discovery."""
    forge.connect_sync(DeviceInfo(port, baudrate=115200, model_name="model"))


@pytest.fixture
def rig() -> Iterator[tuple[SerialForge, SerialForge, FakeBackend]]:
    """Offer two independent connections backed by scripted serial devices."""
    app()
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port=port,
                responses={
                    b"Probe\r\n": b"READY\r\n",
                    b"Read\r\n": f"VALUE:{value}\r\n".encode(),
                    b"Many\r\n": b"VALUE:1\r\nALARM:7\r\nVALUE:2\r\n",
                    b"End\r\n": b"END\r\n",
                    b"Bad\r\n": b"VALUE:bad\r\n",
                    b"Error\r\n": b"ERR:bad\r\n",
                    b"Stream\r\n": b"S:1\r\nS:2\r\n",
                },
            )
            for port, value in (("ONE", 1), ("TWO", 2))
        ]
    )
    forges = (SerialForge(), SerialForge())
    for forge in forges:
        model = forge.add_device(
            "model",
            baudrates=[115200],
            probe=_PROBE,
            serial=SerialConfig(settle_time_s=0),
            runtime=RuntimeConfig(
                stream_emit_interval_ms=10,
                reconnect_initial_s=0.01,
                reconnect_max_s=0.02,
                reprobe_on_reconnect=False,
            ),
        )
        model.add(_PROBE)
    with use_fake_backend(backend):
        try:
            yield *forges, backend
        finally:
            for forge in forges:
                forge.disconnect()
            app().processEvents()


def test_distinct_specs_keep_same_wire_protocol_independent(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Keep distinct business declarations independent with identical text."""
    first, second, backend = rig
    queries = [Spec("Read", r"VALUE:(?P<value>\d+)", int) for _ in range(2)]
    alarms = [
        Spec(pattern=r"ALARM:(?P<code>\d+)", result_type=int) for _ in range(2)
    ]
    received: list[list[Message[Any]]] = [[], []]
    notices: list[list[Message[Any]]] = [[], []]
    threads: list[QThread] = []

    class Receiver(QObject):
        """Receive a real Qt signal on the application thread."""

        @Slot(object)
        def on_alarm(self, message: Message[int]) -> None:
            threads.append(QThread.currentThread())
            notices[0].append(message)

    receiver = Receiver()
    for index, forge in enumerate((first, second)):
        model = forge.devices()[0]
        model.add(queries[index])
        model.add(alarms[index])
        queries[index].received.connect(received[index].append)
    alarms[0].received.connect(receiver.on_alarm)
    alarms[1].received.connect(notices[1].append)
    connect(first)
    connect(second, "TWO")
    first_result = first.send_sync(queries[0])
    second_result = second.send_sync(queries[1])
    backend.transports[0].inject(b"ALARM:11\r\n")
    backend.transports[1].inject(b"ALARM:22\r\n")
    wait(lambda: all(received) and all(notices))
    assert received[0] == [first_result] and received[0][0] is first_result
    assert received[1] == [second_result] and received[1][0] is second_result
    assert first_result.spec is queries[0] and second_result.spec is queries[1]
    assert first_result.data == [1] and second_result.data == [2]
    assert notices[0][0].data == [11] and notices[1][0].data == [22]
    assert notices[0][0].spec is alarms[0] and notices[1][0].spec is alarms[1]
    assert notices[0][0].raw_frames == (b"ALARM:11",)
    assert threads == [app().thread()]


def test_shared_spec_broadcasts_to_all_connected_slots(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Explicit declaration sharing fans out each owner's successful result."""
    first, second, _ = rig
    shared = Spec("Read", r"VALUE:(?P<value>\d+)", int)
    left: list[Message[int]] = []
    right: list[Message[int]] = []
    shared.received.connect(left.append)
    shared.received.connect(right.append)
    for forge in (first, second):
        forge.devices()[0].add(shared)
    connect(first)
    connect(second, "TWO")
    old = first.send_sync(shared)
    first.disconnect()
    current = second.send_sync(shared)
    wait(lambda: bool(left) and bool(right))
    assert left == right == [current]
    assert left[0] is right[0] is current and old is not current
    connect(first)
    next_result = first.send_sync(shared)
    wait(lambda: len(left) == len(right) == 2)
    assert left[-1] is right[-1] is next_result


def test_signal_subscription_precedes_registration_and_initializes_on_main(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Subscribe before model registration and guard first QObject creation."""
    forge, _, _ = rig
    query = Spec("Read", "VALUE:.*")
    observed: list[Message[str]] = []
    errors: list[Exception] = []

    def off_thread() -> None:
        try:
            query.received.connect(observed.append)
        except ConfigError as exc:
            errors.append(exc)

    worker = threading.Thread(target=off_thread)
    worker.start()
    worker.join(2)
    assert not worker.is_alive() and len(errors) == 1
    query.received.connect(observed.append)
    forge.devices()[0].add(query)
    connect(forge)
    assert forge.devices()[0].sealed
    result = forge.send_sync(query)
    wait(lambda: bool(observed))
    assert observed == [result]
    assert "bind" not in vars(SerialForge)


def test_multiline_aggregates_once_and_interleaved_alarm_routes_separately(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Avoid duplicate command notifications for individual response frames."""
    forge, _, _ = rig
    model = forge.devices()[0]
    query = model.add(
        "Many",
        r"VALUE:(?P<value>\d+)",
        int,
        mode=ResponseMode.MULTI,
        count=2,
    )
    alarm = model.add(pattern=r"ALARM:(?P<code>\d+)", result_type=int)
    replies: list[Message[int]] = []
    alarms: list[Message[int]] = []
    callbacks: list[Message[int]] = []
    query.received.connect(replies.append)
    alarm.received.connect(alarms.append)
    connect(forge)
    call = forge.send_async(query, context={"row": 7})
    call.add_done_callback(callbacks.append)
    wait(lambda: bool(replies) and bool(alarms) and bool(callbacks))
    message = call.result()
    assert replies == [message] and callbacks == [message]
    assert replies[0] is callbacks[0] is message
    assert message.data == [1, 2] and message.context["row"] == 7
    assert message.raw_frames == (b"VALUE:1", b"VALUE:2")
    assert message.complete and message.spec is query
    assert alarms[0].data == [7] and alarms[0].spec is alarm


@pytest.mark.parametrize(
    "completion", [MultiCompletion.LEGACY, MultiCompletion.STRICT]
)
def test_multiline_partial_notifies_only_if_status_is_success(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
    completion: MultiCompletion,
) -> None:
    """Notify partial LEGACY OK and suppress STRICT missing-frame errors."""
    forge, _, _ = rig
    query = forge.devices()[0].add(
        "Many",
        r"VALUE:(?P<value>\d+)",
        int,
        mode=ResponseMode.MULTI,
        count=3,
        idle_timeout_s=0.02,
        completion=completion,
    )
    observed: list[Message[int]] = []
    query.received.connect(observed.append)
    connect(forge)
    call = forge.send_async(query)
    wait(lambda: call.done, pump=False)
    app().processEvents()
    message = call.terminal_result()
    assert message.data == [1, 2] and not message.complete
    if completion is MultiCompletion.LEGACY:
        wait(lambda: bool(observed))
        assert observed == [message] and message.ok
    else:
        assert observed == [] and message.status is CommandStatus.TIMEOUT


def test_success_with_empty_parsed_list_is_not_filtered(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Keep successful empty MULTI results despite raw_data being empty."""
    forge, _, _ = rig
    query = forge.devices()[0].add(
        "End", r"VALUE:.*", mode=ResponseMode.MULTI, until="END"
    )
    observed: list[Message[str]] = []
    query.received.connect(observed.append)
    connect(forge)
    result = forge.send_sync(query)
    wait(lambda: bool(observed))
    assert observed[0] is result and result.data == [] and result.complete


@pytest.mark.parametrize(
    ("wire_request", "pattern", "status"),
    [
        ("Silent", r"VALUE:(?P<value>\d+)", CommandStatus.TIMEOUT),
        ("Bad", r"VALUE:(?P<value>.+)", CommandStatus.PARSE_ERROR),
        ("Error", r"VALUE:(?P<value>\d+)", CommandStatus.DEVICE_ERROR),
    ],
)
def test_failed_calls_do_not_emit(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
    wire_request: str,
    pattern: str,
    status: CommandStatus,
) -> None:
    """Keep timeout, parse and device failures on the existing error path."""
    forge, _, _ = rig
    query = forge.devices()[0].add(
        wire_request, pattern, int, timeout_s=0.03, error_pattern="ERR:.*"
    )
    observed: list[Message[int]] = []
    query.received.connect(observed.append)
    connect(forge)
    call = forge.send_async(query)
    wait(lambda: call.done, pump=False)
    app().processEvents()
    assert call.terminal_result().status is status and not observed


def test_no_reply_raw_unknown_and_failed_push_do_not_emit(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Notify only identified parsed data and leave raw observation intact."""
    forge, _, backend = rig
    model = forge.devices()[0]
    write = model.add("Write", mode=ResponseMode.NO_REPLY)
    alarm = model.add(pattern="ALARM:(?P<code>.+)", result_type=int)
    observed: list[Message[Any]] = []
    raw: list[Message[Any]] = []
    write.received.connect(observed.append)
    alarm.received.connect(observed.append)
    forge.received.connect(raw.append)
    connect(forge)
    assert forge.send_sync(write).ok
    assert forge.send_sync("unregistered raw text").ok
    backend.transports[-1].inject(b"UNKNOWN\r\nALARM:bad\r\n")
    wait(lambda: len(raw) == 2)
    assert not observed
    assert all(message.raw_data for message in raw)
    with pytest.raises(CommandError):
        forge.check_errors()


def test_stream_emits_each_frame_and_no_cancel_terminal(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Deliver stream values independently of the never-successful call end."""
    forge, _, backend = rig
    stream = forge.devices()[0].add(
        "Stream", r"S:(?P<value>\d+)", int, mode=ResponseMode.STREAM
    )
    observed: list[Message[int]] = []
    stream.received.connect(observed.append)
    connect(forge)
    call = forge.send_async(stream, context={"stream": 1})
    wait(lambda: len(observed) == 2)
    backend.transports[-1].inject(b"S:3\r\n")
    wait(lambda: len(observed) == 3)
    assert [message.data for message in observed] == [[1], [2], [3]]
    assert all(
        message.category is MessageCategory.STREAM_FRAME
        and message.spec is stream
        and message.request_id == call.request_id
        and message.context["stream"] == 1
        for message in observed
    )
    call.cancel()
    app().processEvents()
    assert len(observed) == 3


def test_busy_main_loop_preserves_signal_but_expires_done_callback(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Distinguish successful execution from per-call callback expiry."""
    forge, _, _ = rig
    query = forge.devices()[0].add("Read", "VALUE:.*")
    observed: list[Message[str]] = []
    callbacks: list[Message[str]] = []
    query.received.connect(observed.append)
    connect(forge)
    call = forge.send_async(query, timeout_s=0.15)
    call.add_done_callback(callbacks.append)
    wait(lambda: call.done, pump=False)
    wait(lambda: call.callback_expired, pump=False)
    assert not observed and not callbacks
    app().processEvents()
    assert observed == [call.result()] and not callbacks


def test_disconnect_drops_queued_results_but_preserves_subscription(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Revoke queued successes when reconnecting even to the same target."""
    forge, _, _ = rig
    query = forge.devices()[0].add("Read", "VALUE:.*")
    binding = query
    observed: list[Message[str]] = []
    binding.received.connect(observed.append)
    connect(forge)
    old = forge.send_sync(query)
    forge.disconnect()
    connect(forge)
    result = forge.send_sync(query)
    wait(lambda: bool(observed))
    assert query is binding
    assert observed == [result] and observed[0] is result and result is not old


def test_automatic_reconnect_revokes_old_queue_and_preserves_subscriptions(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Keep declaration slots across replacement transports and init reruns."""
    forge, _, backend = rig
    query = forge.devices()[0].add("Read", "VALUE:.*")
    binding = query
    observed: list[Message[str]] = []
    binding.received.connect(observed.append)
    connect(forge)
    forge.send_sync(query)
    # A closed fake transport fails the next write, exercising real recovery.
    backend.transports[-1].close()
    failed = forge.send_async(query)
    wait(lambda: len(backend.transports) >= 2, pump=False)
    wait(lambda: forge.state is ConnectionState.CONNECTED, pump=False)
    assert failed.done and not failed.terminal_result().ok
    result = forge.send_sync(query)
    wait(lambda: bool(observed))
    assert observed == [result] and query is binding


def test_old_dispatcher_buffer_cannot_leak_across_reconnect(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Discard events not flushed by the dispatcher until after reconnect."""
    forge, _, backend = rig
    model = forge.devices()[0]
    alarm = model.add(pattern="ALARM:.*")
    observed: list[Message[str]] = []
    alarm.received.connect(observed.append)
    connect(forge)
    core = forge._require_core()
    dispatcher = core._dispatcher
    # Prevent its timer from flushing before the physical connection is lost.
    dispatcher._last_event_emit_at = time.monotonic() + 10
    backend.transports[-1].inject(b"ALARM:old\r\n")
    wait(lambda: bool(dispatcher._events), pump=False)
    backend.transports[-1].close()
    forge.send_async(_PROBE)
    wait(lambda: len(backend.transports) >= 2, pump=False)
    wait(lambda: forge.state is ConnectionState.CONNECTED, pump=False)
    dispatcher.flush_events()
    app().processEvents()
    assert not observed
    backend.transports[-1].inject(b"ALARM:new\r\n")
    # ``flush_events`` above restarted the pump interval, so the new frame may
    # be flushed by the worker before any polling loop sees ``_events`` fill.
    # Observe the public delivery instead of racing that flush.
    wait(lambda: bool(observed))
    assert [message.data for message in observed] == [["ALARM:new"]]


def test_probe_is_excluded_but_initialization_and_heartbeat_emit(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Include live-device internal commands while excluding discovery."""
    forge, _, backend = rig
    # Build a model with initialization and heartbeat before its first use.
    forge.remove_device("model")
    read = Spec("Read", "VALUE:.*")
    model = forge.add_device(
        "model",
        baudrates=[115200],
        probe=_PROBE,
        serial=SerialConfig(settle_time_s=0),
        heartbeat_s=0.03,
    )
    model.add(_PROBE)
    model.add(read)
    model.set_init_sequence([read])
    heartbeats: list[Message[str]] = []
    initial: list[Message[str]] = []
    _PROBE.received.connect(heartbeats.append)
    read.received.connect(initial.append)
    found = forge.scan_sync(port="ONE")
    app().processEvents()
    assert len(found) == 1 and not heartbeats and not initial
    forge.connect_sync(found[0])
    wait(lambda: bool(heartbeats) and bool(initial))
    assert len(initial) == 1 and initial[0].spec is read
    assert initial[0].data == ["VALUE:1"]
    assert all(message.spec is _PROBE and message.ok for message in heartbeats)
    assert len(backend.transports) == 2
    _PROBE.received.disconnect(heartbeats.append)


def test_no_historical_replay_and_native_slot_disconnection(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Create bindings after connection and remove individual native slots."""
    forge, _, _ = rig
    query = forge.devices()[0].add("Read", "VALUE:.*")
    connect(forge)
    forge.send_sync(query)
    binding = query
    observed: list[Message[str]] = []
    other: list[Message[str]] = []
    binding.received.connect(observed.append)
    binding.received.connect(other.append)
    app().processEvents()
    assert not observed and not other
    first = forge.send_sync(query)
    wait(lambda: bool(observed) and bool(other))
    binding.received.disconnect(other.append)
    second = forge.send_sync(query)
    wait(lambda: len(observed) == 2)
    assert observed == [first, second] and other == [first]


def test_signal_respects_qt_receiver_thread(
    rig: tuple[SerialForge, SerialForge, FakeBackend],
) -> None:
    """Support explicitly queued slots on an application-owned worker thread."""
    forge, _, _ = rig
    query = forge.devices()[0].add("Read", "VALUE:.*")
    completed = threading.Event()
    threads: list[QThread] = []

    class Receiver(QObject):
        """Record the native queued slot's actual execution context."""

        @Slot(object)
        def receive(self, message: Message[str]) -> None:
            assert message.spec is query
            threads.append(QThread.currentThread())
            completed.set()

    thread = QThread()
    receiver = Receiver()
    receiver.moveToThread(thread)
    thread.finished.connect(receiver.deleteLater)
    thread.start()
    try:
        query.received.connect(
            receiver.receive, Qt.ConnectionType.QueuedConnection
        )
        connect(forge)
        forge.send_sync(query)
        wait(completed.is_set)
        assert threads == [thread]
    finally:
        thread.quit()
        assert thread.wait(2000)
