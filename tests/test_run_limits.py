"""`--leg`, and what the agent reads of `--cap`, through `cli.main`: what a `-p` run sends."""

from __future__ import annotations

import itertools
import random
from types import SimpleNamespace

import ai
import ai.types.usage
import pytest
from test_agent_messages import _agent
from test_turn_budget import _Setup, _summaries
from turn_driver import js, reply

from js import (
    command_line,
    logins,
    model_client,
    model_metadata,
    model_roles,
    prompt_limit,
    repl,
    routing,
    run_cap,
    session_picker,
)


def _asks_for_summary(request: list[tuple[str, str]]) -> bool:
    return "## Goal" in request[-1][1]


def _sent(monkeypatch, turns) -> list[list[tuple[str, str]]]:
    """Answer each request with what ``turns`` gives for it, or with a summary
    when it asks for one; returns the (role, text) pairs each request held."""
    requests = []

    async def sdk(**kwargs):
        requests.append([
            (message.role, "".join(part.text if part.kind == "text" else str(getattr(part, "result", ""))
                                   for part in message.parts))
            for message in kwargs["messages"]])
        if _asks_for_summary(requests[-1]):
            return reply(text="## Goal\nREAD-THE-FILES\n## Next steps\nthe rest")
        return next(turns)

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 1000)
    return requests


_RUN = ("-u", "http://offline@127.0.0.1:9/v1")


# Plain words take more than four characters a token, random letters about two; of a
# script the tokenizer has no words of, each byte is one.
@pytest.mark.parametrize(("text", "density"), [
    ("one word and another\n" * 3000, 4),
    ("\n".join("".join(random.Random(line).choices("acgt", k=100)) for line in range(600)), 2),
    ("ᎠᏂᏴᏫᏯᎠᏂᏴᏫᏯ\n" * 2000, 1 / 3)])
def test_no_request_of_a_run_passes_its_leg(tmp_path, monkeypatch, capsys, text, density):
    _agent(tmp_path, monkeypatch, {"agent.yaml": "tools: [read]\n"})
    (tmp_path / "a.txt").write_text(text, encoding="utf-8")
    steps = [reply(*((f"c{turn}-{n}", "read", '{"path": "a.txt"}') for n in range(4)), usage=None) for turn in range(6)]
    requests = _sent(monkeypatch, itertools.chain(steps, [reply(text="done", usage=None)]))

    assert js(monkeypatch, *_RUN, "--leg", "20k", "-p", "read them all") == 0

    assert capsys.readouterr().out.startswith("done\n")
    assert max(sum(len(said) / (density if role == "tool" else 4) for role, said in request) for request in requests) < 20_000
    assert any(map(_asks_for_summary, requests))


def test_a_prompt_that_is_too_big_is_not_sent_and_the_run_says_why(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"agent.yaml": "tools: [read]\n"})
    requests = _sent(monkeypatch, iter(()))

    assert js(monkeypatch, *_RUN, "--leg", "5k", "-p", "one word and another " * 5000) == 2

    assert not any(len(text) > 20_000 for request in requests for _role, text in request)
    assert "over --leg 5.0k" in capsys.readouterr().err


def test_the_agent_reads_what_is_left_and_the_warning_before_its_cap_stops_it(tmp_path, monkeypatch, capsys):
    _agent(tmp_path, monkeypatch, {"agent.yaml": "tools: [read]\n"})
    for name in range(40):
        (tmp_path / f"{name}.txt").write_text("one word and another\n" * 2000, encoding="utf-8")
    sizes = [0]

    def cached_reads():
        """Each step reads four files, and all that was sent before comes from the cache."""
        for turn in range(10):
            sizes.append(sum(len(said) for _role, said in requests[-1]) // 4)
            read, written = sizes[-2], sizes[-1] - sizes[-2]
            yield reply(*((f"c{name}", "read", f'{{"path": "{name}.txt"}}') for name in range(4 * turn, 4 * turn + 4)),
                        usage=ai.types.usage.Usage(input_tokens=read, cache_read_tokens=read, cache_write_tokens=written,
                                                   output_tokens=50, raw={"cache_creation_input_tokens": written}))

    requests = _sent(monkeypatch, cached_reads())

    assert js(monkeypatch, *_RUN, "--cap", "90m", "--cap", "250k", "-p", "read them all") == run_cap.EXIT

    capsys.readouterr()
    assert all(after[:len(before)] == before for before, after in itertools.pairwise(requests))
    assert all("\n\n[left: 1h" in request[-1][1] for request in requests[1:])
    assert sum("nearly spent" in text for _role, text in requests[-1]) == 1


def test_the_chat_is_compacted_before_a_request_passes_the_leg(tmp_path, monkeypatch):
    monkeypatch.setattr(run_cap, "leg", 20_000)
    calls = _summaries(monkeypatch)
    setup = _Setup(tmp_path, [{"role": "user", "content": "earlier " * 500}, {"role": "user", "content": "now"}], window=200_000)
    setup.tokens.record_provider_usage(SimpleNamespace(input_tokens=19_000, output_tokens=0),
                                       messages=setup.messages, system="SYSTEM")
    assert setup.fit(phase="preflight") and len(calls) == 1


def test_a_switch_to_another_chat_takes_the_leg_along(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(run_cap, "leg", 100_000)
    monkeypatch.setattr(command_line, "INVOKED", ["-m", "a/b", "--leg", "100K"])
    monkeypatch.setattr(session_picker, "enter_session_dir", lambda _target: None)
    monkeypatch.setattr(repl.os, "execv", lambda _program, words: ran.extend(words))
    repl.exec_session(session_picker.SessionTarget(tmp_path / "a.jsonl", None, None))
    assert command_line.parse(ran[4:]).leg == "100000"


def test_a_prompt_over_the_leg_is_not_asked_of_the_roles_next_model():
    for name in ("one", "two"):
        logins.save_login(logins.Login(name, provider_base_url="http://127.0.0.1:9/v1", provider_api_key="k"))
    asks = [routing.Ask("config", model="smol", roles=model_roles.table(
        {"MODEL_ROLES": {"smol": {"model": "one/a", "fallback": ["two/b"]}}}))]
    pick = routing.resolve(asks).pick
    assert routing.after_failure(asks, pick, prompt_limit.PromptOverLimitError(30_000, 20_000)) is None
    assert routing.after_failure(asks, pick, RuntimeError("no")).model == "b"
