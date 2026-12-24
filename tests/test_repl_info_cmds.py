from __future__ import annotations

import re
from pathlib import Path

from repl_driver import output_of, record_turns, run_async

from js import messages as msgs
from js.config import Config
from js.memory import append_message


def make_cfg(tmp_path: Path) -> Config:
    return Config(
        agent_id="repl-agent",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "repl-agent",
        model="offline-test-model",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        history_file=tmp_path / ".js" / "var" / "sessions" / "repl-agent" / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "repl-agent",
        session_file=tmp_path / ".js" / "var" / "sessions" / "repl-agent" / "repl.jsonl",
        prompts_dir=tmp_path / "prompts" / "repl-agent",
    )


def _printed(monkeypatch, tmp_path, capsys, line: str, *, system: str = "SYSTEM") -> str:
    """What `line` printed, typed into the REPL on make_cfg with the system
    prompt `system`; it is not a turn."""
    monkeypatch.chdir(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    turns = record_turns(monkeypatch)
    printed: list[str] = []

    async def typing(enter):
        printed.append(await output_of(enter, capsys, line))

    run_async(monkeypatch, cfg, typing, system=system)
    assert turns == []
    return printed[0]


def _wording(message: msgs.Message, *fields: str) -> str:
    """The longest stretch of an entry's words that none of its fields fills."""
    return max(message.words(**dict.fromkeys(fields, "\0")).split("\0"), key=len)


def test_stats_gives_the_message_count(tmp_path, monkeypatch, capsys):
    # /stats prints len(state.messages).
    cfg = make_cfg(tmp_path)
    for message in (
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ):
        append_message(cfg.session_file, message)

    out = _printed(monkeypatch, tmp_path, capsys, "/stats")

    assert msgs.TURNS_COUNT.words(messages=msgs.plural(3, "message")) in out


def test_agent_prompt_takes_nothing_after_it(tmp_path, monkeypatch, capsys):
    out = _printed(monkeypatch, tmp_path, capsys, "/agent prompt now", system="YOU ARE A HELPFUL APE")

    assert "HELPFUL APE" not in out
    assert _wording(msgs.USAGE, "usage") in out and "/agent" in out


def test_agent_prompt_prints_system_prompt(tmp_path, monkeypatch, capsys):
    out = _printed(monkeypatch, tmp_path, capsys, "/agent prompt", system="YOU ARE A HELPFUL APE")

    # short prompt -> all of it, and not said to be cut.
    assert "YOU ARE A HELPFUL APE" in out
    assert _wording(msgs.PERSONA_TRUNCATED, "shown", "size") not in out


def test_a_cut_agent_prompt_says_how_much_was_shown(tmp_path, monkeypatch, capsys):
    full = "A" * 100_000
    (tmp_path / "cut").mkdir()
    (tmp_path / "whole").mkdir()

    out = _printed(monkeypatch, tmp_path / "cut", capsys, "/agent prompt", system=full)

    shown = max(map(len, re.findall("A+", out)))
    assert full in out or msgs.PERSONA_TRUNCATED.words(shown=shown, size=len(full)) in out
    # A prompt of just that length is whole, and not said to be cut.
    out = _printed(monkeypatch, tmp_path / "whole", capsys, "/agent prompt", system="A" * shown)
    assert "A" * shown in out and _wording(msgs.PERSONA_TRUNCATED, "shown", "size") not in out
