"""TURN_RULE: the line the REPL draws after each turn, and nowhere else."""

from __future__ import annotations

import asyncio

import ai
import pytest
from repl_driver import run_async

from js import cli, fset, model_client, runtime
from js.config import from_env
from js.control_sequences import SGR

COLUMNS = 60
ROLE_COLOUR = "#123456"
ROLE_ESCAPE = "\x1b[38;2;18;52;86m"


def _rule_rows(out: str) -> list[str]:
    """The rows of ``out`` drawn wholly with a TURN_RULE character."""
    glyphs = {rule[0] for rule in fset.TURN_RULES.values() if rule}
    return [row for row in out.split("\n") if (plain := SGR.sub("", row)) and set(plain) <= glyphs]


def _repl(monkeypatch, tmp_path, lines, turn, rule: str | None):
    monkeypatch.setenv("COLUMNS", str(COLUMNS))
    monkeypatch.chdir(tmp_path)
    home = tmp_path / ".js"
    home.mkdir(exist_ok=True)
    jsrc = f"fset COLOR_TURN_RULE {ROLE_COLOUR}\n"
    if rule is not None:
        jsrc += f"fset TURN_RULE {rule}\n"
    (home / "jsrc").write_text(jsrc, encoding="utf-8")
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), lines, wait=True)


async def _answer(cfg, system, messages, telemetry, **kwargs):
    print("an answer")
    messages.append({"role": "assistant", "content": "an answer"})


def test_an_unknown_turn_rule_is_refused_and_each_value_is_taken():
    assert fset.set_entry("TURN_RULE", "thick") is not None
    assert "TURN_RULE" not in fset.overrides()
    for value in fset.TURN_RULES:
        assert fset.set_entry("TURN_RULE", value) is None
        assert fset.lookup("TURN_RULE") == value


def test_the_rule_is_tight_by_default_in_the_host_colour_else_the_separator_colour():
    assert fset.lookup("TURN_RULE") == "tight"
    assert fset.hex_for("COLOR_TURN_RULE") == fset.hex_for("COLOR_SEPARATOR")
    fset.set_entry("HOST_COLOR", "#abcdef")
    assert fset.hex_for("COLOR_TURN_RULE") == "#abcdef"


@pytest.mark.parametrize("value,glyph,blank_rows", [
    (None, "─", 0), ("tight", "─", 0), ("dotted", "┄", 0), ("spaced", "─", 1),
])
def test_each_turn_ends_with_one_rule_of_its_character_in_its_role(
        monkeypatch, tmp_path, capsys, value, glyph, blank_rows):
    _repl(monkeypatch, tmp_path, ["one", "two"], _answer, value)
    out = capsys.readouterr().out
    rows = _rule_rows(out)
    assert [SGR.sub("", row) for row in rows] == [glyph * (COLUMNS - 1)] * 2
    assert all(ROLE_ESCAPE in row for row in rows)
    above = out.split("\n")
    for index, row in enumerate(above):
        if row in rows:
            assert above[index - blank_rows - 1].strip() == "an answer"
            assert all(not line.strip() for line in above[index - blank_rows:index])


def test_none_draws_no_rule(monkeypatch, tmp_path, capsys):
    _repl(monkeypatch, tmp_path, ["one", "two"], _answer, "none")
    out = capsys.readouterr().out
    assert "an answer" in out
    assert _rule_rows(out) == []


async def _fails(cfg, system, messages, telemetry, **kwargs):
    raise RuntimeError("the provider fell over")


async def _cancelled(cfg, system, messages, telemetry, **kwargs):
    raise asyncio.CancelledError


@pytest.mark.parametrize("turn", [_fails, _cancelled], ids=["failed", "cancelled"])
def test_a_turn_that_fails_or_is_cancelled_ends_with_the_rule(monkeypatch, tmp_path, capsys, turn):
    _repl(monkeypatch, tmp_path, ["one"], turn, "tight")
    assert len(_rule_rows(capsys.readouterr().out)) == 1


def _answering_model(monkeypatch):
    def stream(**kwargs):
        return model_client.ModelStreamResult(text="ok", tool_calls=[], reasoning="", usage=None,
                                             finish_reason="stop", assistant_message=ai.assistant_message("ok"))

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)


@pytest.mark.parametrize("output", [[], ["--json"], ["--json-stream"]], ids=["text", "json", "json-stream"])
def test_a_prompt_run_draws_no_rule(monkeypatch, tmp_path, capsys, output):
    monkeypatch.setenv("COLUMNS", str(COLUMNS))
    monkeypatch.chdir(tmp_path)
    _answering_model(monkeypatch)
    assert cli.main(["-p", "hi", "--no-save", "--url", "openai+http://model@local.test/v1", *output]) == 0
    captured = capsys.readouterr()
    assert _rule_rows(captured.out) == []
    assert _rule_rows(captured.err) == []
