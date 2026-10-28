"""Static checks for inferred declarations, handles and unified messages."""

from typing import assert_type

from serialforge import Message, ResponseMode, SerialForge, Spec
from serialforge.advanced import (
    CommandCall,
    CompletionReason,
    MultiCompletion,
    TimeoutPolicy,
)


def check(forge: SerialForge) -> None:
    """Check inferred and explicit result types through both send paths."""
    model = forge.add_device(
        "pump", baudrates=[9600], probe="ID?", probe_pattern="PUMP"
    )
    text = Spec("Read", "VALUE:.*")
    integer = Spec("ReadInt", r"(?P<value>\d+)", int)
    assert_type(text, Spec[str])
    assert_type(text.timeout_s, float | TimeoutPolicy)
    assert_type(integer, Spec[int])
    assert_type(model.add(text), Spec[str])
    assert_type(model.add("Other", "TEXT"), Spec[str])
    assert_type(model.add("OtherInt", r"(?P<value>\d+)", int), Spec[int])
    assert_type(forge.send_async(integer), CommandCall[int])
    assert_type(forge.send_sync(text), Message[str])
    assert_type(model.add(pattern="EVENT"), Spec[str])
    multi = model.add(
        "ReadMany",
        r"VALUE:(?P<value>\d+)",
        int,
        mode=ResponseMode.MULTI,
        count=2,
        completion=MultiCompletion.STRICT,
    )
    assert_type(multi, Spec[int])
    call = forge.send_async(multi)
    assert_type(call.terminal_result(), Message[int])
    assert_type(call.terminal_result().data, list[int])
    assert_type(call.terminal_result().completion_reason, CompletionReason)
    assert_type(call.terminal_result().complete, bool)
