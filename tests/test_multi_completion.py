"""Exercise explicit MULTI completion using a deterministic protocol clock."""

from __future__ import annotations

from typing import Any, TypedDict

import pytest

from serialforge import CommandSpec, CommandStatus, ResponseMode, Spec
from serialforge.advanced import CompletionReason, MultiCompletion
from serialforge.errors import CommandError
from tests.test_command_dispatcher import make_dispatcher


class _Target(TypedDict, total=False):
    """Provide either optional completion target to the public constructor."""

    count: int
    until: str


@pytest.mark.parametrize("criterion", [{"count": 2}, {"until": "END"}])
@pytest.mark.parametrize(
    "completion", [MultiCompletion.LEGACY, MultiCompletion.STRICT]
)
def test_missing_multi_target_retains_partial_result(
    criterion: _Target, completion: MultiCompletion
) -> None:
    """Keep legacy idle OK while strict idle reports an incomplete timeout."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    spec = Spec(
        "Read",
        r"VALUE:(?P<value>\d+)",
        int,
        mode=ResponseMode.MULTI,
        completion=completion,
        idle_timeout_s=0.2,
        **criterion,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:7")
    now[0] = 0.21
    dispatcher.pump()
    result = results[0]
    strict = completion is MultiCompletion.STRICT
    assert result.status is (
        CommandStatus.TIMEOUT if strict else CommandStatus.OK
    )
    assert result.completion_reason is (
        CompletionReason.IDLE_TIMEOUT if strict else CompletionReason.IDLE
    )
    assert not result.complete
    assert result.spec is spec
    assert result.data == [7] and result.raw_frames == (b"VALUE:7",)


@pytest.mark.parametrize("completion", list(MultiCompletion))
def test_explicit_multi_completion_success(completion: MultiCompletion) -> None:
    """Count and idle completion disclose exactly how the response ended."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    criterion: _Target = (
        {} if completion is MultiCompletion.IDLE else {"count": 2}
    )
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        completion=completion,
        idle_timeout_s=0.2,
        **criterion,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:1")
    dispatcher.receive_frame(b"VALUE:2")
    if completion is MultiCompletion.IDLE:
        assert results == []
        now[0] = 0.21
        dispatcher.pump()
    assert results[0].ok and results[0].complete
    assert results[0].completion_reason is (
        CompletionReason.IDLE
        if completion is MultiCompletion.IDLE
        else CompletionReason.COUNT
    )


@pytest.mark.parametrize("with_data", [False, True])
def test_strict_until_keeps_end_marker_out_of_values(with_data: bool) -> None:
    """An explicit terminator can close an empty or nonempty result."""
    dispatcher, registry, _, results, _, _ = make_dispatcher()
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        until="END",
        completion=MultiCompletion.STRICT,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    if with_data:
        dispatcher.receive_frame(b"VALUE:1")
    dispatcher.receive_frame(b"END")
    assert results[0].ok and results[0].complete
    assert results[0].completion_reason is CompletionReason.UNTIL
    assert results[0].raw_frames[-1] == b"END"
    assert results[0].data == (["VALUE:1"] if with_data else None)


@pytest.mark.parametrize("completion", list(MultiCompletion))
def test_no_reply_times_out_before_any_idle_success(
    completion: MultiCompletion,
) -> None:
    """Every completion policy requires a response before idle can succeed."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    options: _Target = (
        {} if completion is MultiCompletion.IDLE else {"count": 2}
    )
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        completion=completion,
        timeout_s=0.1,
        **options,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    now[0] = 0.11
    dispatcher.pump()
    assert results[0].status is CommandStatus.TIMEOUT
    assert results[0].completion_reason is CompletionReason.FIRST_TIMEOUT
    assert not results[0].complete and not results[0].raw_frames


def test_events_do_not_extend_strict_idle_and_late_frames_are_drained() -> None:
    """Unrelated reports cannot keep a query alive or satisfy its successor."""
    dispatcher, registry, writes, results, _, now = make_dispatcher()
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
        idle_timeout_s=0.2,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:1")
    now[0] = 0.19
    dispatcher.receive_frame(b"REPORT unrelated")
    dispatcher.pump()
    assert results == []
    now[0] = 0.21
    dispatcher.pump()
    assert results[0].completion_reason is CompletionReason.IDLE_TIMEOUT
    dispatcher.submit(spec)
    dispatcher.receive_frame(b"VALUE:late")
    dispatcher.pump()
    assert len(writes) == 1
    now[0] = 0.42
    dispatcher.pump()
    assert len(writes) == 2 and len(results) == 1
    dispatcher.receive_frame(b"VALUE:2")
    dispatcher.receive_frame(b"VALUE:3")
    assert results[1].data == ["VALUE:2", "VALUE:3"]


def test_protocol_total_timeout_retains_partial_values() -> None:
    """Matching frames cannot extend the protocol's total response budget."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=3,
        completion=MultiCompletion.STRICT,
        idle_timeout_s=0.2,
        total_timeout_s=0.25,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:1")
    now[0] = 0.19
    dispatcher.receive_frame(b"VALUE:2")
    now[0] = 0.26
    dispatcher.pump()
    assert results[0].completion_reason is CompletionReason.TOTAL_TIMEOUT
    assert results[0].data == ["VALUE:1", "VALUE:2"]
    assert not results[0].complete


@pytest.mark.parametrize(
    ("frame", "status", "reason"),
    [
        (b"ERR", CommandStatus.DEVICE_ERROR, CompletionReason.DEVICE_ERROR),
        (b"VALUE:bad", CommandStatus.PARSE_ERROR, CompletionReason.PARSE_ERROR),
    ],
)
def test_multi_error_preserves_previous_values_and_error_frame(
    frame: bytes,
    status: CommandStatus,
    reason: CompletionReason,
) -> None:
    """Protocol and parser failures retain the partial response for callers."""
    dispatcher, registry, _, results, _, _ = make_dispatcher()
    spec = Spec(
        "Read",
        r"VALUE:(?P<value>.+)",
        int,
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
        error_pattern="ERR",
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:7")
    dispatcher.receive_frame(frame)
    assert results[0].status is status
    assert results[0].completion_reason is reason
    assert results[0].raw_frames == (b"VALUE:7", frame)
    assert results[0].data == [7] and not results[0].complete


@pytest.mark.parametrize(
    "options",
    [
        {"completion": "strict", "mode": ResponseMode.MULTI, "count": 2},
        {"completion": MultiCompletion.STRICT},
        {"completion": MultiCompletion.STRICT, "mode": ResponseMode.MULTI},
        {
            "completion": MultiCompletion.IDLE,
            "mode": ResponseMode.MULTI,
            "count": 2,
        },
        {
            "completion": MultiCompletion.IDLE,
            "mode": ResponseMode.MULTI,
            "until": "END",
        },
    ],
)
def test_invalid_completion_declarations_fail(
    options: dict[str, Any],
) -> None:
    """Reject ambiguous policies without altering legacy constructor support."""
    for constructor in (Spec, CommandSpec):
        with pytest.raises(CommandError):
            constructor("Read", "VALUE:.*", **options)


def test_legacy_command_spec_without_target_still_supports_idle() -> None:
    """Keep the old CommandSpec-only idle declaration compatible."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    spec = CommandSpec("Read", "VALUE:.*", mode=ResponseMode.MULTI)
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:1")
    now[0] = 0.31
    dispatcher.pump()
    assert results[0].ok and results[0].complete
    assert results[0].completion_reason is CompletionReason.IDLE


def test_queued_deadline_expires_without_writing() -> None:
    """The call deadline includes exclusive queue time before first write."""
    dispatcher, registry, writes, results, _, now = make_dispatcher()
    blocker = Spec("Wait", "READY", timeout_s=5)
    queued = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
    )
    registry.register(blocker, queued)
    dispatcher.submit(blocker)
    call = dispatcher.submit(queued)
    call.deadline = 0.2
    dispatcher.pump()
    now[0] = 0.21
    dispatcher.pump()
    assert writes == [b"Wait\r\n"]
    assert results[0].request_id == call.request_id
    assert results[0].completion_reason is CompletionReason.DEADLINE
    assert results[0].sent == b"" and not results[0].complete


def test_first_response_timeout_starts_after_queue_time() -> None:
    """Waiting behind another request does not consume protocol first wait."""
    dispatcher, registry, writes, results, _, now = make_dispatcher()
    blocker = Spec("Wait", "READY", timeout_s=5)
    queued = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
        timeout_s=0.2,
    )
    registry.register(blocker, queued)
    dispatcher.submit(blocker)
    dispatcher.submit(queued)
    dispatcher.pump()
    now[0] = 1
    dispatcher.receive_frame(b"READY")
    dispatcher.pump()
    assert writes == [b"Wait\r\n", b"Read\r\n"]
    now[0] = 1.19
    dispatcher.pump()
    assert len(results) == 1
    now[0] = 1.21
    dispatcher.pump()
    assert results[1].completion_reason is CompletionReason.FIRST_TIMEOUT


def test_deadline_wins_and_completion_is_retained_once() -> None:
    """One terminal result survives deadline and later lifecycle actions."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
        idle_timeout_s=0.2,
        total_timeout_s=0.2,
    )
    registry.register(spec)
    call = dispatcher.submit(spec)
    call.deadline = 0.2
    dispatcher.pump()
    dispatcher.receive_frame(b"VALUE:1")
    now[0] = 0.21
    dispatcher.pump()
    dispatcher.cancel_ticket(call)
    dispatcher.set_connected(False)
    assert len(results) == 1
    assert results[0].completion_reason is CompletionReason.DEADLINE
    assert results[0].data == ["VALUE:1"]


@pytest.mark.parametrize("raw", [False, True])
def test_write_completion_does_not_claim_device_confirmation(raw: bool) -> None:
    """Successful RAW/NO_REPLY writes carry no response-completeness claim."""
    dispatcher, registry, _, results, _, _ = make_dispatcher()
    spec = Spec("Send", mode=ResponseMode.NO_REPLY)
    registry.register(spec)
    dispatcher.submit("Raw" if raw else spec)
    dispatcher.pump()
    assert results[0].ok and not results[0].complete
    assert results[0].completion_reason is CompletionReason.WRITE


@pytest.mark.parametrize(
    ("first_frame", "total_timeout_s", "late_at", "reason"),
    [
        (False, -1.0, 0.21, CompletionReason.FIRST_TIMEOUT),
        (True, -1.0, 0.21, CompletionReason.IDLE_TIMEOUT),
        (True, 0.1, 0.11, CompletionReason.TOTAL_TIMEOUT),
    ],
)
def test_late_frame_cannot_win_race_with_timeout_pump(
    first_frame: bool,
    total_timeout_s: float,
    late_at: float,
    reason: CompletionReason,
) -> None:
    """Enforce response deadlines even when the next read beats the pump."""
    dispatcher, registry, _, results, _, now = make_dispatcher()
    spec = Spec(
        "Read",
        "VALUE:.*",
        mode=ResponseMode.MULTI,
        count=2 if first_frame else 1,
        completion=MultiCompletion.STRICT,
        timeout_s=0.2,
        idle_timeout_s=0.2,
        total_timeout_s=total_timeout_s,
    )
    registry.register(spec)
    dispatcher.submit(spec)
    dispatcher.pump()
    if first_frame:
        dispatcher.receive_frame(b"VALUE:1")
    now[0] = late_at
    dispatcher.receive_frame(b"VALUE:late")
    assert results[0].status is CommandStatus.TIMEOUT
    assert results[0].completion_reason is reason
    assert b"VALUE:late" not in results[0].raw_frames
