"""A role's entries: a family with its lowest version picks among the models
`js --list-models` has cached, and `model_roles.ask` goes on to the next entry
when a request fails."""

from __future__ import annotations

import asyncio
import itertools
import re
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
    routing,
    session_catalog,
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
    """What the role `smol` runs on with ``choices``, main first, as each before it fails."""
    main, *fallback = choices
    store = {"MODEL": "cpa/main", "MODEL_ROLES": {"smol": {"model": main, "fallback": fallback}}, **settings_}
    asks = [routing.Ask("config", model=store["MODEL"], roles=model_roles.table(store)), routing.Ask("smol", model="smol")]
    found, route = [], routing.resolve(asks)
    while route is not None and route.model:
        found.append(f"{route.provider_id}/{route.model}")
        route = routing.after_failure(asks, route.pick, RuntimeError("no"))
    return found


def test_a_family_takes_its_newest_version_from_the_cached_lists():
    _serve(cpa_gpt=["exp/free/gpt-6-luna", "free/gpt-6-luna", "opencode-go/gpt-5.6-luna", "opencode-go/gpt-6-luna",
                    "gpt-6-luna-mini", "gpt-6.1-terra"])

    # The fewest `/`, `free` last, then by name; 5.6 is too old and -mini another family.
    assert _models(LUNA) == ["cpa-gpt/opencode-go/gpt-6-luna"]
    assert _models("gpt-luna >= 7") == []
    assert _models("GPT-luna>=6.0") == _models(LUNA)


def test_the_chats_login_comes_first_then_the_newest_version():
    _serve(cpa=["opencode-go/claude-haiku-5-5"], cpa_ant=["claude-haiku-4-5-20251001", "claude-haiku-5-5"],
           zeta=["opencode-go/claude-haiku-6"])

    assert _models(HAIKU) == ["cpa/opencode-go/claude-haiku-5-5"]
    assert _models(HAIKU, MODEL="cpa-ant/x") == ["cpa-ant/claude-haiku-5-5"]
    assert _models(HAIKU, MODEL="cpa-gpt/x") == ["zeta/opencode-go/claude-haiku-6"]


def test_a_makers_own_api_is_asked_only_when_the_chat_runs_on_it():
    _serve(cpa=["claude-haiku-5-5"])
    for name, host in (("anthropic", "api.anthropic.com"), ("mine", "api.anthropic.com")):
        logins.save_login(logins.Login(name, provider_base_url=f"https://{host}", provider_api_key="k"))
        logins.cache_models(name, ["claude-haiku-5-5", "claude-haiku-6"])

    assert _models(HAIKU) == ["cpa/claude-haiku-5-5"]
    assert _models(HAIKU, MODEL="anthropic/claude-opus-5-6") == ["anthropic/claude-haiku-6"]
    assert _models("anthropic/claude-haiku-5-5") == ["anthropic/claude-haiku-5-5"]  # written by hand
    # A short name in a role goes by the same rule, as main or fallback.
    logins.cache_models("anthropic", ["claude-sonnet-5-6"])
    assert _models("sonnet") == []
    assert _models("cpa/x", "sonnet") == ["cpa/x"]
    assert _models("sonnet", MODEL="anthropic/x") == ["anthropic/claude-sonnet-5-6"]
    # So does one that settings, an agent.yaml or a model's own call names; one that is typed may go there.
    for source, there in ((routing.MODEL_FLAG, True), (routing.MODEL_COMMAND, True), (routing.SET, True),
                          (routing.CONFIG, False), (routing.ENV, False), ("agent look", False), ("task", False)):
        route = routing.resolve([routing.Ask(source, model="sonnet")])
        assert route.provider_id == ("anthropic" if there else None)
        assert there or "`anthropic/…`" in route.pick.refusal().words()
    # Nor does the main chat's role, on nothing yet or once its first model has run elsewhere.
    for choices in (["sonnet"], ["claude-sonnet >= 5"], ["cpa/x", "sonnet"], ["anthropic/x", "sonnet"]):
        assert [at for at in _models(*choices, MODEL=None) if "sonnet" in at] == []
    for first, then in (("haiku", "sonnet"), (HAIKU, "claude-sonnet >= 5")):
        table = {"default": {"model": first, "fallback": [then]}}
        asks = [routing.Ask("config", model="default", roles=table)]
        route = routing.resolve(asks)
        assert route.provider_id == "cpa"
        assert routing.after_failure(asks, route.pick, RuntimeError("no")) is None
    # The only login there is was meant.
    for name in ("cpa", "mine"):
        logins.remove_login(name)
    assert _models("sonnet", MODEL=None) == _models("claude-sonnet >= 5", MODEL=None) == ["anthropic/claude-sonnet-5-6"]


def test_a_title_that_keeps_failing_is_not_asked_for_every_turn(monkeypatch, tmp_path):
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
    assert len(asked) == chat_title.TRIES_MAX < 5


def test_choices_go_in_order_and_one_with_nothing_here_is_passed_over():
    _serve(cpa_ant=["claude-haiku-5-5", "claude-sonnet-5-5"])

    assert _models("claude-sonnet >= 5.6", LUNA, HAIKU) == ["cpa-ant/claude-haiku-5-5"]
    assert _models("anthropic/claude-haiku-5-5", "gone/x", "cpa-ant/unlisted", HAIKU) == [
        "cpa-ant/unlisted", "cpa-ant/claude-haiku-5-5"]
    # With nothing of its own here it does not turn to the main model.
    assert _models(LUNA) == []


@pytest.mark.parametrize(("bad", "choice"), [
    ("gpt-luna > 6", "gpt-luna > 6"),
    ({"model": "cpa/x", "fallback": [7]}, 7),
    ({"model": "cpa/x >= 5"}, "cpa/x >= 5"),
])
def test_a_choice_that_reads_as_neither_is_refused(bad, choice):
    with pytest.raises(ValueError) as refused:
        model_roles.check({"smol": bad})
    assert str(refused.value) == msgs.ROLE_CHOICE_BAD.text(role="smol", choice=choice)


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
    return SimpleNamespace(settings={"MODEL": "cpa/main", "MODEL_ROLES": {"smol": {"model": LUNA, "fallback": [HAIKU]}}, "AUTO_TITLE": True},
                           session_file=session, provider_id=None, model="cpa/main")


def test_a_model_that_fails_or_answers_nothing_gives_way_to_the_next(monkeypatch, tmp_path):
    _serve(cpa=["empty"], cpa_gpt=["gpt-6-luna"], cpa_ant=["claude-haiku-5-5"])
    asked = _answers(monkeypatch, {"gpt-6-luna": RuntimeError("no"), "empty": " ", "claude-haiku-5-5": "yes"})
    cfg = _cfg(tmp_path)
    cfg.settings["MODEL_ROLES"]["smol"]["fallback"].insert(0, "cpa/empty")

    assert asyncio.run(model_roles.ask("smol", "hi", cfg)) == "yes"
    assert asked == ["gpt-6-luna", "empty", "claude-haiku-5-5"]
    # The next title starts where this one ended.
    assert asyncio.run(model_roles.ask("smol", "hi", cfg)) == "yes"
    assert asked[3:] == ["claude-haiku-5-5"]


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
    failed = msgs.ROLE_MORE_FAILED.format(model="gpt-6-luna", more=1)
    assert fset.plain(bar(cfg.session_file)) == msgs.TOPBAR_NO_TITLE.words(reason=failed)
    assert capsys.readouterr() == ("", "")
    # `/name auto` is asked for, so it gets the reason.
    with pytest.raises(model_roles.NoAnswerError) as refused:
        asyncio.run(chat_title.title_now(cfg, messages))
    assert failed in str(refused.value) and "out of luck" in str(refused.value)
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
    # A long chat is not sent whole.
    assert sum(map(len, re.findall("x{9,}", prompt))) <= chat_title.MAX_CONTEXT


# --- short names ------------------------------------------------------------

def _route(name: str, **roles) -> routing.ModelRoute:
    return routing.resolve([routing.Ask("config", model="cpa/main", roles=roles), routing.Ask("flag", model=name)])


def test_a_short_name_runs_the_newest_plain_model_however_its_version_is_written():
    _serve(cpa=["claude-opus-4-20250514", "claude-opus-5-5", "claude-opus-5.6-fast", "anthropic/claude-opus-5.6",
                "claude-opus-5-6-20261020", "grok-4.20", "grok-4.3", "grok-5-voice", "accounts/x/models/glm-5p4",
                "glm-5.3", "glm-5.5-flash"])

    assert _route("opus").model == "anthropic/claude-opus-5.6"
    assert _route("grok").model == _route("fast", fast="grok >= 4.20").model == "grok-4.3"
    assert (_route("glm").model, _route("GLM flash").model) == ("accounts/x/models/glm-5p4", "glm-5.5-flash")


def test_a_short_name_runs_the_pin_or_its_own_model_and_never_the_default_one():
    _serve(cpa=["main", "claude-opus-5-6"])

    assert _route("opus", opus="cpa/claude-opus-5-5").model == "claude-opus-5-5"
    # A key and a name typed in another spelling are the same name.
    for key, typed in itertools.product(("glm-flash", "glm flash", "GLM Flash"), repeat=2):
        table = model_roles.table({"MODEL_ROLES": {key: "cpa/main"}})
        assert routing.resolve([routing.Ask("config", roles=table), routing.Ask("flag", model=typed)]).model == "main"
    # A server somebody named gets the word, whatever the logins list and with none here.
    for named in ({"provider_id": "cpa"}, {"base_url": "http://127.0.0.1:9/v1"}):
        route = routing.resolve([routing.Ask("config", **named), routing.Ask("flag", model="opus")])
        assert (route.model, route.base_url) == ("opus", "http://127.0.0.1:9/v1")
    route = _route("sol", default="cpa/main")
    assert not route.model
    with pytest.raises(ValueError, match="sol"):
        routing.require(route)


# --- the lists and --verify -------------------------------------------------

def test_a_list_js_models_fetched_is_there_for_the_pick(monkeypatch):
    logins.save_login(logins.Login("cpa-gpt", provider_base_url="http://127.0.0.1:9/v1", provider_api_key="k"))
    monkeypatch.setattr(logins, "test_login_with_metadata", lambda login: (
        ["gpt-6-luna"], {"gpt-6-luna": logins.ModelCacheMetadata(context_window=32768)}))
    assert _models(LUNA) == []

    listings.search_models("luna", None)

    assert _models(LUNA) == ["cpa-gpt/gpt-6-luna"]
    assert logins.cached_metadata("cpa-gpt")["gpt-6-luna"].context_window == 32768


def test_verify_names_each_entry_nothing_here_can_run(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _serve(cpa=["main"], cpa_gpt=["gpt-6-luna"])

    def errors(**roles) -> list[str]:
        settings_file.update(paths.global_settings_file(), {"MODEL_ROLES": roles})
        return [error for error in verify.verify() if "MODEL_ROLES" in error]

    assert errors(smol=LUNA, fast="cpa/main", slow={"model": LUNA, "effort": "high"}) == []
    named = errors(smol={"model": HAIKU, "fallback": [LUNA, "anthropic/claude-haiku-5-5", "cpa/typo"]}, look=HAIKU)
    entries = (HAIKU, LUNA, "anthropic/claude-haiku-5-5", "cpa/typo")
    assert sorted(entry for line in named for entry in entries if entry in line) == sorted(
        [HAIKU, "anthropic/claude-haiku-5-5", "cpa/typo", HAIKU])
    # A list is no role: the file is refused with the shape to write.
    [refused] = errors(smol=[HAIKU, LUNA])
    assert settings_file.shown(paths.global_settings_file()) in refused
    assert msgs.ROLE_SHAPE_BAD.text(role="smol") in refused
