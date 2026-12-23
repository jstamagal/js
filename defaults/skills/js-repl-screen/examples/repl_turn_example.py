"""End-to-end REPL test: type a line, a fake model answers, check the screen,
the session file and screen.log.

Only the model boundary is stubbed, so the real REPL loop, turn queue,
runtime, display, transcript and session store all run.

The file name does not start with `test_`, so the suite never collects it
from here. Copy it into tests/ as `tests/test_<topic>.py` and run
`just test-file tests/test_<topic>.py`, or run it where it is, from the repo
root (pytest collects a file named on the command line whatever its name):

    PYTHONPATH=tests uv run --extra test pytest -q -n0 -p conftest --rootdir . \
        defaults/skills/js-repl-screen/examples/repl_turn_example.py
"""

from repl_driver import run_async
from turn_driver import reply

from js import runtime
from js.config import from_env
from js.memory import load_replay_messages

ANSWER = "Hello from the fake model"


def test_a_typed_line_gets_a_streamed_answer_on_screen(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)  # HOME is already tmp_path (tests/conftest.py)
    calls = []

    async def fake_stream(**kwargs):
        calls.append(list(kwargs["messages"]))  # copy: the runtime appends to the list afterwards
        kwargs["on_text"](ANSWER)
        return reply(text=ANSWER)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", fake_stream)

    run_async(monkeypatch, from_env(), ["say hi"], wait=True)

    assert len(calls) == 1 and "say hi" in str(calls[0][-1])
    assert ANSWER in capsys.readouterr().out  # the stub screen mirrors the scrollback to stdout
    [session] = (tmp_path / ".js" / "var" / "sessions").rglob("session.jsonl")
    assert [m["role"] for m in load_replay_messages(session)] == ["user", "assistant"]
    log = (session.parent / "screen.log").read_text(encoding="utf-8")
    assert "say hi" in log and ANSWER in log
