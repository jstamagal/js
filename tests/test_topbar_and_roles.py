"""The top bar (TOPBAR_FORMAT, %T and %D), model roles (MODEL_ROLES and
their fallback), and naming a chat by itself (chat_title)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import (
    chat_title,
    fset,
    model_roles,
    session_catalog,
    setcmd,
    settings,
    settings_file,
    status_bar,
)

BAR = dict(clock="23:59", provider="cpa", model="claude-opus-5-5", context_tokens=0, phase="",
           output_tokens=None, throbber="", agent_id="defaultagent", session_short="repl-x", cache_pct=None)


def _plain(width: int, fmt: str, **fields) -> str:
    return fset.plain(status_bar.status_line(width, fmt=fmt, **{**BAR, **fields})).rstrip()


# --- top bar ------------------------------------------------------------------

def test_topbar_shows_title_left_and_directory_right():
    line = _plain(60, "js — %T%|%D", title="Model roles", directory="~/js")
    assert line.startswith("js — Model roles") and line.endswith("~/js")
    assert len(fset.plain(status_bar.status_line(60, fmt="%T", title="x", **BAR))) == 60


def test_topbar_drops_the_directory_first_when_short():
    line = _plain(30, "js — %T%|%D", title="Model roles and tabs", directory="~/.js/home/a/very/long/dir")
    assert line == "js — Model roles and tabs"


def test_untitled_chat_leaves_no_title():
    assert _plain(40, "js — %T%|%D", title=None, directory="~").startswith("js —")
    assert "None" not in _plain(40, "%T|%D", title=None, directory=None)


def test_topbar_format_default_and_none_hides_it():
    with fset.held():
        assert status_bar.topbar_format() == status_bar.TOPBAR_DEFAULT_FORMAT
        assert setcmd.fset_command("TOPBAR_FORMAT none").error is None
        assert status_bar.topbar_format() is None
        assert setcmd.fset_command("TOPBAR_FORMAT %T").error is None
        assert status_bar.topbar_format() == "%T"
        assert setcmd.fset_command("-TOPBAR_FORMAT").changed
        assert status_bar.topbar_format() == status_bar.TOPBAR_DEFAULT_FORMAT


def test_a_path_under_the_home_directory_shows_as_tilde():
    home = str(Path.home())
    assert settings_file.shown(home) == "~"
    assert settings_file.shown(home + "/js") == "~/js"
    assert settings_file.shown("/srv/x") == "/srv/x"


# --- roles --------------------------------------------------------------------

def test_role_falls_back_along_its_chain_to_model():
    store = {"MODEL": "cpa/opus", "EFFORT": "high", "MODEL_ROLES": {"fast": "local/qwen"}}
    # Default is MODEL and EFFORT; a role that falls back to it borrows the
    # model, not the main chat's effort.
    assert model_roles.resolve("default", store) == model_roles.Assignment("cpa/opus", "high", "default")
    assert model_roles.resolve("task-high", store) == model_roles.Assignment("cpa/opus", None, "default")
    assert model_roles.resolve("smol", store) == model_roles.Assignment("local/qwen", None, "fast")
    assert model_roles.resolve("task-high", store).source == "default"
    assert model_roles.resolve("smol", store, fallback=False) is None


def test_role_entry_takes_an_effort_and_custom_roles_are_listed():
    store = {"MODEL": "m", "MODEL_ROLES": {"slow": {"model": "cpa/opus", "effort": "high"}, "my-role": "x/y"}}
    assert model_roles.resolve("slow", store) == model_roles.Assignment("cpa/opus", "high", "slow")
    assert model_roles.resolve("my-role", store).model == "x/y"
    assert model_roles.resolve("unknown", store).model == "m"
    assert model_roles.names(store)[-1] == "my-role"
    assert model_roles.names(store)[:2] == ["default", "smol"]


def test_set_role_writes_model_roles_and_default_writes_model(tmp_path):
    path = tmp_path / "settings.json"
    model_roles.set_role(path, "vision", "anthropic/claude-sonnet-5-5")
    model_roles.set_role(path, "slow", "cpa/opus", "high")
    model_roles.set_role(path, "default", "cpa/claude-opus-5-5", "xhigh")
    layer = settings_file.read(path).settings
    # A file with no MODEL_ROLES starts from the stock roles, so smol stays.
    assert model_roles.table(layer) == {"smol": settings.spec_for("MODEL_ROLES").default["smol"],
                                        "vision": "anthropic/claude-sonnet-5-5",
                                        "slow": {"model": "cpa/opus", "effort": "high"}}
    assert model_roles.own("default", layer) == ("cpa/claude-opus-5-5", "xhigh")
    model_roles.set_role(path, "vision", None)
    assert "vision" not in model_roles.table(settings_file.read(path).settings)


def test_ask_returns_none_for_an_unset_role():
    cfg = SimpleNamespace(settings={"MODEL": "", "MODEL_ROLES": {}}, session_file=None)
    assert asyncio.run(model_roles.ask("smol", "hi", cfg)) is None


# --- chat titles --------------------------------------------------------------

@pytest.mark.parametrize(("raw", "expected"), [
    ('{"title": "Top bar for js", "needsRefinement": false}', ("Top bar for js", False)),
    ('```json\n{"title": "Fix request", "needsRefinement": true}\n```', ("Fix request", True)),
    ('"Quoted title."', ("Quoted title", False)),
    ('{"title": "title"}', (None, False)),
    ("", (None, False)),
])
def test_parse_answer(raw, expected):
    assert chat_title.parse_answer(raw) == expected


def test_long_title_is_cut_on_a_word():
    title, _ = chat_title.parse_answer(json.dumps({"title": "word " * 60}))
    assert len(title) <= chat_title.MAX_TITLE and title.endswith("...") and "wor..." not in title


def test_first_title_uses_the_first_message_and_later_ones_the_thread():
    one = [{"role": "user", "content": "make the bar blue"}]
    prompt = chat_title.build_prompt(one, None, "js")
    assert "Generate a title" in prompt and prompt.endswith("User message:\nmake the bar blue")
    assert '"js"' in prompt
    many = [*one, {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            {"role": "tool", "content": "secret tool output"}, {"role": "user", "content": "now the login"}]
    again = chat_title.build_prompt(many, "Blue bar", None)
    assert "Regenerate the title" in again and '"Blue bar"' in again
    assert "USER:\nmake the bar blue" in again and "ASSISTANT:\ndone" in again
    assert "secret tool output" not in again
    assert chat_title.build_prompt([{"role": "assistant", "content": "hi"}], None, None) is None


def test_context_keeps_the_first_user_message_within_budget():
    sections = [("USER", "first " * 2000)] + [("ASSISTANT", "a" * 3000), ("USER", "u" * 3000)] * 10
    text = chat_title.format_context(sections)
    assert len(text) <= chat_title.MAX_CONTEXT
    assert text.startswith(chat_title.OMITTED + "USER:\nfirst")


def _chat(tmp_path, monkeypatch, answers, auto=True):
    session = tmp_path / "session.jsonl"
    session.write_text("")
    asked: list[str] = []

    async def fake_ask(role, prompt, cfg, **kwargs):
        asked.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(model_roles, "ask", fake_ask)
    cfg = SimpleNamespace(settings={"AUTO_TITLE": auto}, session_file=session)
    return cfg, session, asked


def test_after_turn_titles_an_untitled_chat_once(tmp_path, monkeypatch):
    cfg, session, asked = _chat(tmp_path, monkeypatch, ['{"title": "Blue top bar", "needsRefinement": false}'])
    messages = [{"role": "user", "content": "add a blue bar"}]

    async def run():
        await chat_title.after_turn(cfg, messages)
        assert chat_title.after_turn(cfg, messages) is None

    asyncio.run(run())
    assert session_catalog.session_title(session) == "Blue top bar"
    assert len(asked) == 1


def test_a_guess_is_refined_once_from_the_thread(tmp_path, monkeypatch):
    cfg, session, asked = _chat(tmp_path, monkeypatch, [
        '{"title": "Fix request", "needsRefinement": true}',
        '{"title": "Login crash on resume", "needsRefinement": true}'])
    messages = [{"role": "user", "content": "fix this"}]

    async def run():
        await chat_title.after_turn(cfg, messages)
        messages.extend([{"role": "assistant", "content": "the login crashes on resume"},
                         {"role": "user", "content": "yes fix that"}])
        await chat_title.after_turn(cfg, messages)
        assert chat_title.after_turn(cfg, messages) is None

    asyncio.run(run())
    assert session_catalog.session_title(session) == "Login crash on resume"
    assert "Regenerate" in asked[1] and '"Fix request"' in asked[1]


def test_auto_title_off_and_a_named_chat_are_left_alone(tmp_path, monkeypatch):
    cfg, session, asked = _chat(tmp_path, monkeypatch, [], auto=False)
    assert chat_title.after_turn(cfg, [{"role": "user", "content": "x"}]) is None
    cfg.settings["AUTO_TITLE"] = True
    session_catalog.append_title(session, "Mine")
    assert chat_title.after_turn(cfg, [{"role": "user", "content": "x"}]) is None
    assert asked == []


def test_a_failed_title_call_leaves_the_chat_untitled(tmp_path, monkeypatch):
    cfg, session, _ = _chat(tmp_path, monkeypatch, [])

    async def broken(*args, **kwargs):
        raise RuntimeError("no route")

    monkeypatch.setattr(model_roles, "ask", broken)

    async def run():
        await chat_title.after_turn(cfg, [{"role": "user", "content": "x"}])

    asyncio.run(run())
    assert session_catalog.session_title(session) is None
    assert chat_title.due(cfg)
