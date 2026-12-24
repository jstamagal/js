"""A role's choices (`model_roles.candidates`): a family with its lowest
version picks among the models `js --list-models` has cached, and `ask` goes
on to the next model when one fails."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from js import (
    chat_title,
    fset,
    history_record,
    listings,
    logins,
    memory,
    messages as msgs,
    model_client,
    model_roles,
    paths,
    repl,
    session_catalog,
    settings,
    settings_file,
    verify,
)

LUNA, HAIKU = "gpt-luna >= 6", "claude-haiku >= 5.5"


def _serve(**lists: list[str]) -> None:
    """A login named by each keyword (`_` for `-`) with those models cached."""
    for name, models in lists.items():
        name = name.replace("_", "-")
        logins.save_login(logins.Login(name, provider_base_url="http://127.0.0.1:9/v1", provider_api_key="k"))
        logins.cache_models(name, models)


def _models(*choices, **settings_) -> list[str]:
    store = {"MODEL": "cpa/main", "MODEL_ROLES": {"smol": list(choices)}, **settings_}
    return [found.model for found in model_roles.candidates("smol", store, model_roles.listed())]


def test_a_family_takes_its_version_or_newer_from_the_cached_lists():
    _serve(cpa_gpt=["exp/free/gpt-6-luna", "free/gpt-6-luna", "opencode-go/gpt-5.6-luna", "opencode-go/gpt-6-luna",
                    "gpt-6-luna-mini", "gpt-6.1-terra"])

    # The fewest `/`, `free` last, then by name; 5.6 is too old and -mini another family.
    assert _models(LUNA) == ["cpa-gpt/opencode-go/gpt-6-luna", "cpa-gpt/free/gpt-6-luna", "cpa-gpt/exp/free/gpt-6-luna"]
    assert _models("gpt-luna >= 5.6")[-1] == "cpa-gpt/opencode-go/gpt-5.6-luna"
    assert _models("GPT-luna>=6.0") == _models(LUNA)


def test_the_chats_login_comes_first_then_the_newest_version():
    _serve(cpa=["opencode-go/claude-haiku-5-5"], cpa_ant=["claude-haiku-4-5-20251001", "claude-haiku-5-5", "claude-haiku-5-5-20260301"],
           zeta=["opencode-go/claude-haiku-6"])

    assert _models(HAIKU) == ["cpa/opencode-go/claude-haiku-5-5", "zeta/opencode-go/claude-haiku-6", "cpa-ant/claude-haiku-5-5",
                              "cpa-ant/claude-haiku-5-5-20260301"]


def test_a_makers_own_api_is_asked_only_when_the_chat_runs_on_it():
    _serve(cpa=["claude-haiku-5-5"])
    for name, host in (("anthropic", "api.anthropic.com"), ("mine", "api.anthropic.com")):
        logins.save_login(logins.Login(name, provider_base_url=f"https://{host}", provider_api_key="k"))
        logins.cache_models(name, ["claude-haiku-5-5", "claude-haiku-6"])

    assert _models(HAIKU) == ["cpa/claude-haiku-5-5"]
    assert _models(HAIKU, MODEL="anthropic/claude-opus-5-6") == ["anthropic/claude-haiku-6", "anthropic/claude-haiku-5-5",
                                                                  "cpa/claude-haiku-5-5"]
    assert _models("anthropic/claude-haiku-5-5") == ["anthropic/claude-haiku-5-5"]  # written by hand


def test_a_title_that_keeps_failing_is_asked_for_twice_and_no_more(monkeypatch, tmp_path):
    _serve(cpa=["claude-haiku-5-5"])
    asked = []

    async def stream(**request):
        asked.append(request["model_id"])
        raise RuntimeError("Your credit balance is too low")

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    cfg = _cfg(tmp_path)

    async def turns():
        for _ in range(5):
            if (task := chat_title.after_turn(cfg, [{"role": "user", "content": "add a blue bar"}])) is not None:
                await task

    asyncio.run(turns())
    assert len(asked) == 2


def test_choices_go_in_order_and_one_with_nothing_here_is_passed_over():
    _serve(cpa_ant=["claude-haiku-5-5", "claude-sonnet-5-5"])

    assert _models("claude-sonnet >= 5.6", LUNA, HAIKU) == ["cpa-ant/claude-haiku-5-5"]
    assert _models("anthropic/claude-haiku-5-5", "cpa-ant/unlisted", HAIKU) == ["cpa-ant/unlisted", "cpa-ant/claude-haiku-5-5"]
    # With nothing of its own here it does not turn to the main model; a lone
    # exact model stays, to say what it lacks.
    assert _models(LUNA) == []
    assert _models("anthropic/claude-haiku-5-5") == ["anthropic/claude-haiku-5-5"]


def test_the_stock_smol_prefers_sonnet_and_ends_at_haiku():
    _serve(cpa_ant=["claude-haiku-5-5", "claude-sonnet-5-5", "claude-sonnet-5-6"],
           cpa_gpt=["gpt-6.1-terra", "opencode-go/gpt-6-luna"])

    found = model_roles.candidates("smol", settings.seed_defaults(), model_roles.listed())
    assert [one.model for one in found] == ["cpa-ant/claude-sonnet-5-6", "cpa-gpt/gpt-6.1-terra",
                                            "cpa-gpt/opencode-go/gpt-6-luna", "cpa-ant/claude-haiku-5-5"]


def test_the_older_ways_to_write_a_role_and_an_effort_for_a_list():
    _serve(cpa_gpt=["gpt-6-luna"])
    for written, expected in (("x/y", ("x/y", None)), ({"model": "x/y", "effort": "low"}, ("x/y", "low")),
                              (LUNA, ("cpa-gpt/gpt-6-luna", None)),
                              ({"model": [HAIKU, LUNA], "effort": "low"}, ("cpa-gpt/gpt-6-luna", "low"))):
        found = model_roles.resolve("smol", {"MODEL": "m", "MODEL_ROLES": {"smol": written}})
        assert (found.model, found.effort) == expected


@pytest.mark.parametrize("bad", ["gpt-luna > 6", ["gpt-luna >= six"], [7], {"model": ["cpa/x >= 5"]}])
def test_a_choice_that_reads_as_neither_is_refused(bad):
    with pytest.raises(ValueError, match="gpt-luna >= 6"):
        model_roles.check({"smol": bad})


# --- asking ---------------------------------------------------------------

def _answers(monkeypatch, answers: dict[str, object]) -> list[str]:
    """Every model request answered from ``answers`` by model id, an exception raised."""
    asked: list[str] = []

    async def stream(**request):
        asked.append(request["model_id"])
        answer = answers[request["model_id"]]
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text=answer, usage=None)

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    return asked


def _cfg(tmp_path) -> SimpleNamespace:
    session = tmp_path / "session.jsonl"
    session.write_text("")
    return SimpleNamespace(settings={"MODEL": "cpa/main", "MODEL_ROLES": {"smol": [LUNA, HAIKU]}, "AUTO_TITLE": True},
                           session_file=session, provider_id=None, model="cpa/main")


def test_a_model_that_fails_or_answers_nothing_gives_way_to_the_next(monkeypatch, tmp_path):
    _serve(cpa_gpt=["free/gpt-6-luna", "gpt-6-luna"], cpa_ant=["claude-haiku-5-5"])
    asked = _answers(monkeypatch, {"gpt-6-luna": RuntimeError("no"), "free/gpt-6-luna": " ", "claude-haiku-5-5": "yes"})

    assert asyncio.run(model_roles.ask("smol", "hi", _cfg(tmp_path))) == "yes"
    assert asked == ["gpt-6-luna", "free/gpt-6-luna", "claude-haiku-5-5"]


def test_a_role_with_nothing_here_says_so_and_asks_no_other_model(monkeypatch, tmp_path):
    asked = _answers(monkeypatch, {})

    with pytest.raises(model_roles.NoAnswerError, match=LUNA):
        asyncio.run(model_roles.ask("smol", "hi", _cfg(tmp_path)))
    assert asked == []


def test_a_title_no_model_wrote_shows_in_the_top_bar_until_one_arrives(monkeypatch, tmp_path, capsys):
    _serve(cpa_gpt=["gpt-6-luna"], cpa_ant=["claude-haiku-5-5"])
    answers = {"gpt-6-luna": RuntimeError("out of luck"), "claude-haiku-5-5": RuntimeError("no")}
    _answers(monkeypatch, answers)
    cfg, messages = _cfg(tmp_path), [{"role": "user", "content": "add a blue bar"}]
    bar = repl._top_title

    async def turn():
        await chat_title.after_turn(cfg, messages)

    assert bar(cfg.session_file) is None
    asyncio.run(turn())
    assert fset.plain(bar(cfg.session_file)) == msgs.TOPBAR_NO_TITLE.words(reason="gpt-6-luna and 1 more failed")
    assert capsys.readouterr() == ("", "")
    # `/name auto` is asked for, so it gets the reason.
    with pytest.raises(model_roles.NoAnswerError, match="cpa-gpt/gpt-6-luna and 1 more failed: .*out of luck"):
        asyncio.run(chat_title.title_now(cfg, messages))
    answers["claude-haiku-5-5"] = '{"title": "Blue bar"}'
    asyncio.run(turn())
    assert bar(cfg.session_file) == "Blue bar"


@pytest.mark.parametrize("turns", [1, 3000])
def test_a_resumed_untitled_chat_is_titled_whatever_opens_it(monkeypatch, tmp_path, turns):
    """The history a compacted chat resumes with, as `scripts/claude2js` leaves
    it too: the summary first, a note js wrote near the end."""
    _serve(cpa_ant=["claude-haiku-5-5"])
    cfg = _cfg(tmp_path)
    prompts: list[str] = []

    async def stream(**request):
        prompts.append(request["messages"][-1].text)
        return SimpleNamespace(text='{"title": "Export button"}', usage=None)

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    messages = [memory.compaction_summary_message("The export button was rebuilt."),
                *[{"role": role, "content": f"{role} {n} " + "x" * 400} for n in range(turns) for role in ("user", "assistant")],
                history_record.js_message("<js-reminder>This chat moved to js.</js-reminder>"),
                {"role": "user", "content": "go on\n\n<js-reminder>Task t1 finished.</js-reminder>"},
                {"role": "assistant", "content": "It works."}]

    async def turn():
        await chat_title.after_turn(cfg, messages)

    asyncio.run(turn())
    assert session_catalog.session_title(cfg.session_file) == "Export button"
    [prompt] = prompts
    assert "The export button was rebuilt." in prompt and "go on" in prompt and "It works." in prompt
    assert "js-reminder" not in prompt and "moved to js" not in prompt
    assert len(prompt) < 2 * chat_title.MAX_CONTEXT


# --- the lists and --verify -------------------------------------------------

def test_a_list_fetched_for_list_models_is_there_for_the_pick(monkeypatch):
    logins.save_login(logins.Login("cpa-gpt", provider_base_url="http://127.0.0.1:9/v1", provider_api_key="k"))
    monkeypatch.setattr(logins, "test_login", lambda login: ["gpt-6-luna"])
    assert _models(LUNA) == []

    listings.search_models("luna", None)

    assert _models(LUNA) == ["cpa-gpt/gpt-6-luna"]


def test_verify_names_a_role_nothing_here_can_run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _serve(cpa=["main"], cpa_gpt=["gpt-6-luna"])

    def errors(**roles) -> list[str]:
        settings_file.update(paths.global_settings_file(), {"MODEL_ROLES": roles})
        return [error for error in verify.verify() if "MODEL_ROLES" in error]

    assert errors(smol=[HAIKU, LUNA], fast="cpa/main", slow={"model": LUNA, "effort": "high"}) == []
    [named] = errors(smol=[HAIKU, "anthropic/claude-haiku-5-5", "cpa/typo"], fast=LUNA)
    assert "smol" in named and HAIKU in named
    [refused] = errors(smol="gpt-luna > 6")
    assert settings_file.shown(paths.global_settings_file()) in refused
