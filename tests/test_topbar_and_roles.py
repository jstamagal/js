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
    settings_file,
    status_bar,
)

BAR = dict(clock="23:59", provider="cpa", model="claude-opus-5-5", context_tokens=0, phase="",
           output_tokens=None, throbber="", agent_id="defaultagent", session_short="repl-x", cache_pct=None)


def _plain(width: int, fmt: str, **fields) -> str:
    return fset.plain(status_bar.status_line(width, fmt=fmt, **{**BAR, **fields})).rstrip()


# --- top bar ------------------------------------------------------------------

def test_an_untitled_chat_does_not_show_none():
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


def test_a_path_as_shown_still_names_the_same_file():
    home = str(Path.home())
    for path in (home, home + "/js", "/srv/x"):
        assert Path(settings_file.shown(path)).expanduser() == Path(path)


# --- roles --------------------------------------------------------------------

def test_an_unset_role_borrows_along_its_chain():
    roles = model_roles.table({"MODEL_ROLES": {"default": {"model": "cpa/opus", "effort": "high"}, "vision": "local/qwen"}})
    # One that borrows from default takes the model, not the main chat's effort.
    assert model_roles.lookup("default", roles) == model_roles.Entry("cpa/opus", effort="high")
    assert model_roles.lookup("slow", roles) == model_roles.lookup("commit", roles) == model_roles.Entry("cpa/opus")
    assert model_roles.lookup("visual-design", roles) == model_roles.Entry("local/qwen")
    assert model_roles.lookup("tiny", roles) is None


def test_roles_of_ones_own_are_listed_with_the_known():
    store = {"MODEL": "default", "MODEL_ROLES": {"my-role": "x/y"}}
    assert sorted(model_roles.names(store)) == sorted(["my-role", *(role.name for role in model_roles.ROLES)])


def test_ask_returns_none_for_an_unset_role():
    cfg = SimpleNamespace(settings={"MODEL": "cpa/main", "MODEL_ROLES": {}}, session_file=None, model="cpa/main")
    assert asyncio.run(model_roles.ask("tiny", "hi", cfg)) is None


# --- chat titles --------------------------------------------------------------

@pytest.mark.parametrize(("raw", "expected"), [
    ('{"title": "Top bar for js", "needsRefinement": false}', ("Top bar for js", False)),
    ('```json\n{"title": "Fix request", "needsRefinement": true}\n```', ("Fix request", True)),
    ('"Quoted title"', ("Quoted title", False)),
    ('{"title": "title"}', (None, False)),
    ("", (None, False)),
])
def test_parse_answer(raw, expected):
    assert chat_title.parse_answer(raw) == expected


def test_long_title_is_cut_to_fit():
    title, _ = chat_title.parse_answer(json.dumps({"title": "word " * 60}))
    assert len(title) <= chat_title.MAX_TITLE and title.startswith("word word")


def test_first_title_uses_the_first_message_and_later_ones_the_thread():
    one = [{"role": "user", "content": "make the bar blue"}]
    prompt = chat_title.build_prompt(one, None, "js")
    assert chat_title.initial_prompt("js") in prompt and "make the bar blue" in prompt
    assert '"js"' in prompt
    many = [*one, {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
            {"role": "tool", "content": "secret tool output"}, {"role": "user", "content": "now the login"}]
    again = chat_title.build_prompt(many, "Blue bar", None)
    assert chat_title.regenerate_prompt("Blue bar", None) in again and '"Blue bar"' in again
    (user, asked), (assistant, answer), (user_again, later) = chat_title.thread_sections(many)
    assert user == user_again != assistant
    assert [asked, answer, later] == ["make the bar blue", "done", "now the login"]
    thread = again.replace(chat_title.regenerate_prompt("Blue bar", None), "")
    assert all(said in thread for said in (user, asked, assistant, answer, later))
    assert "secret tool output" not in again
    assert chat_title.build_prompt([{"role": "assistant", "content": "hi"}], None, None) is None


def test_context_keeps_the_first_user_message_within_budget():
    sections = [("USER", "first " * 2000)] + [("ASSISTANT", "a" * 3000), ("USER", "u" * 3000)] * 10
    text = chat_title.format_context(sections)
    assert len(text) <= chat_title.MAX_CONTEXT
    assert chat_title.OMITTED in text
    before, found, rest = text.partition("first first")
    # The chat stays in its order, and what is left out is from later on.
    assert found and "USER" in before and "aaa" not in before and "uuu" in rest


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
    assert "the login crashes on resume" in asked[1] and '"Fix request"' in asked[1]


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
