import pytest
from test_turn_call import _cut, _done, _Turn

from js import messages as msgs, turn_call


@pytest.mark.parametrize("max_out", [None, 1000, 32000])
def test_escalation_notice_names_a_known_cap_or_the_provider_default(tmp_path, monkeypatch, max_out):
    monkeypatch.setattr(turn_call.model_metadata, "resolve_max_output", lambda *args, **kwargs: None)
    notices = []
    monkeypatch.setattr(turn_call.stream_transport, "say_or_print_for_caller",
                        lambda level, said: notices.append(said))
    turn = _Turn(tmp_path, monkeypatch, [_cut(""), _done("finished")], max_out=max_out)
    assert turn.call().result.text == "finished"
    assert [call["max_output_tokens"] for call in turn.calls] == [max_out, 64000]
    [notice] = notices
    assert notice.fields["after"] == 64000
    if max_out is None:
        assert notice.message is msgs.MAX_OUTPUT_DEFAULT_ESCALATED
    else:
        assert notice.message is msgs.MAX_OUTPUT_ESCALATED
        assert notice.fields["before"] == max_out
