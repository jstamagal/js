"""Each call in a model's tool-call batch keeps an identity of its own: calls
whose arguments do not parse, calls to an unknown tool, and calls sharing one
id are each answered once and replay balanced."""

import ai
import ai.types.messages
import pytest
from ai.providers import history_utils
from turn_driver import recording, registry, run

from js import history_record, tool_args, tool_calls
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry

P = tool_calls.PendingToolCall


def _read_registry(handler=lambda path: path):
    return ToolRegistry(tools=(Tool(name="read", description="test", handler=handler,
                                    params={"path": {"type": "string"}}, required=("path",)),),
                        aliases={})


@pytest.mark.parametrize("name", ["write", "patch"])
def test_distinct_malformed_calls_are_each_answered(tmp_path, monkeypatch, name):
    tool, received = recording(name, {"path": {"type": "string"}, "content": {"type": "string"}},
                               required=("path", "content"))
    turn = run(tmp_path, monkeypatch, registry(tool), [[
        ("first", name, '{"path":"a","content":"one'),
        ("second", name, '{"path":"b","content":"two'),
    ]])
    history_utils.validate(turn.received[-1])
    assert [call_id for call_id, _, _ in turn.calls()] == ["first", "second"]
    results = turn.results()
    assert list(results) == ["first", "second"]
    assert all("ERROR" in content for content in results.values())
    assert received == []


def test_malformed_identity_leaves_valid_duplicates_folded():
    tool = Tool(name="write", description="test", handler=lambda **args: "ok",
                params={"path": {"type": "string"}}, required=("path",))
    calls = [P(str(index), "write", [raw]) for index, raw in enumerate([
        '{"path":"ok"}', '{ "path": "ok" }', '{"path":"a', '{"path":"b',
    ])]
    retained, stats = tool_calls.normalize_tool_call_batch(calls, ToolRegistry(tools=(tool,), aliases={}))
    assert [call.id for call in retained] == ["0", "2", "3"]
    assert (stats.duplicate, stats.invalid) == (1, 2)


def test_unknown_tool_keeps_its_parse_failure():
    raw = '{"path":"broken'
    with pytest.raises(ValueError) as failure:
        tool_args.repair_jsonish(raw)
    empty = ToolRegistry(tools=(), aliases={})
    retained, stats = tool_calls.normalize_tool_call_batch(
        [P("bad", "unknown_tool", [raw]), P("valid", "unknown_tool", ["{}"])], empty)
    assert str(failure.value) in retained[0].validation_error
    assert retained[1].validation_error == empty.unavailable_error("unknown_tool")
    assert all(call.unavailable for call in retained)
    assert stats.invalid == 2


@pytest.mark.parametrize("identifier", ["same", ""])
@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("own_replies", [False, True])
def test_calls_sharing_an_id_get_results_of_their_own(tmp_path, monkeypatch, identifier, malformed, own_replies):
    tool, received = recording("read", {"path": {"type": "string"}}, required=("path",))
    calls = [(identifier, "read", '{"path":"A"}'), (identifier, "read", '{"path":"B"}')]
    if malformed:
        calls = [(call_id, name, raw[:-2]) for call_id, name, raw in calls]
    turn = run(tmp_path, monkeypatch, registry(tool), [[call] for call in calls] if own_replies else [calls])
    history_utils.validate(turn.received[-1])
    ids = [call_id for call_id, _, _ in turn.replayed_calls()]
    assert len(ids) == len(set(ids)) == 2
    assert ids[0] == identifier
    results = [m for m in turn.messages if m.get("role") == "tool"]
    assert len({m["tool_call_id"] for m in results}) == 2
    if malformed:
        assert all("ERROR" in m["content"] for m in results)
        assert received == []
    else:
        assert sorted(args["path"] for args in received) == ["A", "B"]


def _sent(message, calls):
    """The message a later request sends for the reply ``message``, its calls normalized to ``calls``."""
    record = history_record.assistant_record(
        message, calls, reasoning_content="", reasoning_blocks=None, provider_metadata=None,
        incomplete_reason=None, provider_id="p", model_id="m")
    [sent] = history_record.history_to_ai_messages("", [record], provider_id="p", model_id="m")
    return sent


def test_positions_survive_dedup_and_ids_already_in_the_batch():
    raw = [("same", '{"path":"A"}'), ("same", '{"path":"A"}'),
           ("same", '{"path":"B"}'), ("same_2", '{"path":"C"}'),
           ("same", '{"path":"D"}')]
    calls = [P(identifier, "read", [args]) for identifier, args in raw]
    message = ai.assistant_message(*[ai.types.messages.ToolCallPart(
        tool_call_id=identifier, tool_name="read", tool_args=args, provider_metadata={"p": {"source": index}},
    ) for index, (identifier, args) in enumerate(raw)])
    retained, stats = tool_calls.normalize_tool_call_batch(calls, _read_registry())
    ids = [call.id for call in retained]
    assert len(ids) == len(set(ids)) == 4
    assert (ids[0], ids[2]) == ("same", "same_2")
    assert stats.duplicate == 1
    sent = _sent(message, retained)
    assert [part.tool_call_id for part in sent.tool_calls] == ids
    assert [part.tool_args for part in sent.tool_calls] == [args for _, args in (raw[0], *raw[2:])]
    # The item an endpoint stored for a part names the ids the reply had: it
    # is sent back only up to the first call the batch dropped.
    assert [part.provider_metadata for part in sent.tool_calls] == [{"p": {"source": 0}}, None, None, None]


def test_signed_reasoning_after_a_renamed_call_is_left_out():
    calls = [P("same", "read", [raw]) for raw in ['{"path":"a', '{"path":"b']]
    retained, _ = tool_calls.normalize_tool_call_batch(calls, _read_registry())
    assert len({call.id for call in retained}) == 2
    signed = ai.types.messages.ReasoningPart(text="signed", provider_metadata={"sig": "opaque"})
    preceding = ai.types.messages.ReasoningPart(text="before", provider_metadata={"sig": "before"})
    message = ai.assistant_message(preceding, *[ai.types.messages.ToolCallPart(
        tool_call_id="same", tool_name="read", tool_args=call.arguments(),
    ) for call in calls], signed)
    sent = _sent(message, retained)
    assert len(sent.tool_calls) == 2
    assert [part.text for part in sent.parts if part.kind == "reasoning"] == ["before"]
    assert sent.parts[0].provider_metadata == preceding.provider_metadata
