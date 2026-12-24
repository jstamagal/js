"""What runs on a model role (`js.model_roles`): where a role's name is read,
how a run goes on when a model of it is not here or fails, and what js does
with nothing set."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import ai
import httpx2
import pytest
import yaml
from turn_driver import reply

from js import (
    chat_title,
    cli,
    logins,
    memory,
    model_client,
    model_roles,
    paths,
    providers,
    repl_model_commands,
    retry,
    run_assembly,
    runtime,
    settings,
    settings_file,
)
from js.config import from_env
from js.conversation import Conversation
from js.repl_state import ReplState
from js.toolkit import ToolContext, subagents
from js.toolkit.registry import stock_registry


@pytest.fixture(autouse=True)
def two_logins(monkeypatch, tmp_path, no_main_model):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(retry, "backoff", lambda _n, _budget: 0)
    for name in ("one", "two"):
        logins.save_login(logins.Login(name, sdk_provider_id="openai", provider_base_url=f"http://{name}.test/v1",
                                       provider_api_key="k"))


def _roles(**roles) -> None:
    settings_file.update(paths.global_settings_file(), {"MODEL_ROLES": roles})


def _refused(status: int, message: str) -> ai.ProviderAPIError:
    return ai.ProviderStatusError(message, provider="openai", is_retryable=status == 503, http_context=ai.errors.HTTPErrorContext(
        status_code=status, response=httpx2.Response(status)))


CREDIT = "Your credit balance is too low"


@pytest.fixture
def asked(monkeypatch):
    """The models requests went to, answered by ``asked.answers``: an error is raised."""
    class Asked(list):
        answers: dict = {}

    seen = Asked()

    async def stream(**request):
        seen.append(request["model_id"])
        answer = seen.answers.get(request["model_id"], "done")
        if isinstance(answer, Exception):
            raise answer
        return reply(text=answer)

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    return seen


def _agent(tmp_path, manifest: str) -> None:
    directory = tmp_path / ".js" / "etc" / "agents" / "seat"
    directory.mkdir(parents=True)
    (directory / "agent.yaml").write_text(manifest, encoding="utf-8")
    (directory / "01-prompt.md").write_text("SEAT\n", encoding="utf-8")


def _chat(model: str | None = None) -> Conversation:
    settled = run_assembly.settle(from_env(cwd=Path.cwd()), model=model)
    return Conversation(settled.config, "SYSTEM", registry=stock_registry().select(()), context=ToolContext(cwd=Path.cwd()),
                        telemetry=runtime.Telemetry(settled.config.session_file))


# --- where a role's name is read ----------------------------------------------

@pytest.mark.parametrize("where", ["-m", "JS_MODEL", "MODEL", "agent.yaml"])
def test_a_role_runs_by_its_name_at_its_effort(monkeypatch, tmp_path, where):
    # `fast` is a model of the default's login too: the role wins.
    logins.cache_models("one", ["main", "fast"])
    _roles(default="one/main", fast={"model": "two/quick", "effort": "low"})
    _agent(tmp_path, "model: fast\ntools: []\n" if where == "agent.yaml" else "tools: []\n")
    if where == "MODEL":
        settings_file.update(paths.global_settings_file(), {"MODEL": "fast"})
    elif where == "JS_MODEL":
        monkeypatch.setenv("JS_MODEL", "fast")
    cfg = from_env(agent_id="seat", cwd=tmp_path, save_session=False)

    cfg = run_assembly.settle(cfg, model="fast" if where == "-m" else None).config

    assert (cfg.provider_id, cfg.model, cfg.reasoning_effort) == ("two", "quick", "low")


def test_an_effort_given_with_the_role_wins(tmp_path):
    _roles(default="one/main", fast={"model": "two/quick", "effort": "low"})
    _agent(tmp_path, "model: fast\nreasoning: high\ntools: []\n")
    cfg = from_env(agent_id="seat", cwd=tmp_path, save_session=False)

    assert run_assembly.settle(cfg).config.reasoning_effort == "high"
    # -m names the role for the run, so agent.yaml's effort is not its.
    assert run_assembly.settle(cfg, model="fast").config.reasoning_effort == "low"
    assert run_assembly.settle(cfg, model="fast", reasoning="max").effort == "max"


def test_model_command_takes_a_role_with_its_effort_and_refuses_an_unset_one():
    _roles(default={"model": "one/main", "effort": "high"}, fast={"model": "two/quick", "effort": "low"})
    cfg = from_env(cwd=Path.cwd(), save_session=False)
    state = ReplState(settings=dict(cfg.settings), live_set={"EFFORT": "max"})

    def runs() -> tuple:
        turn = state.config_for_turn(cfg)
        return turn.provider_id, turn.model, turn.reasoning_effort

    assert runs() == ("one", "main", "max")
    assert repl_model_commands.main_model("fast", state, cfg) is None
    assert runs() == ("two", "quick", "low")
    assert "js --login" in repl_model_commands.main_model("tiny", state, cfg)
    assert runs() == ("two", "quick", "low")


# --- going on to the next entry -----------------------------------------------

def test_an_entry_with_no_login_is_passed_over_and_the_turn_says_so(asked, capsys):
    _roles(tiny={"model": "gone/x", "fallback": ["anthropic/y", "two/quick"]})

    asyncio.run(_chat("tiny").ask("hi"))

    assert asked == ["quick"]
    [line] = [line for line in capsys.readouterr().err.splitlines() if "two/quick" in line]
    assert "gone/x" in line and "anthropic/y" in line


def test_a_failure_no_retry_cures_moves_the_chat_for_the_rest_of_the_run(asked, capsys):
    _roles(default={"model": "one/main", "fallback": ["two/quick"], "effort": "low"})
    asked.answers = {"main": _refused(400, CREDIT)}
    chat = _chat()

    async def talk():
        await chat.ask("hi")
        await chat.ask("again")

    asyncio.run(talk())

    assert asked == ["main", "quick", "quick"]
    [line] = [line for line in capsys.readouterr().err.splitlines() if CREDIT in line]
    assert "one/main" in line and "two/quick" in line
    # Its replies are the second model's, and one line for each user's message is in the chat.
    stamp = memory.last_reply_stamp(chat.cfg.session_file)
    assert (stamp["provider"], stamp["model"], stamp["role"], stamp["reasoning"]) == ("two", "quick", "default", "low")
    assert [message["role"] for message in chat.messages] == ["user", "assistant"] * 2


def test_a_failure_a_retry_can_cure_is_retried_first(asked):
    _roles(default={"model": "one/main", "fallback": ["two/quick"]})
    settings_file.update(paths.global_settings_file(), {"RETRY_COUNT_MAX": 2})
    asked.answers = {"main": _refused(503, "busy")}

    asyncio.run(_chat().ask("hi"))

    assert asked == ["main"] * 3 + ["quick"]


def test_with_no_entry_left_the_error_ends_the_turn_and_the_next_starts_at_the_main_model(asked):
    _roles(default={"model": "one/main", "fallback": ["two/quick"]})
    asked.answers = {"main": _refused(400, CREDIT), "quick": _refused(401, "bad key")}
    chat = _chat()

    with pytest.raises(ai.ProviderStatusError, match="bad key"):
        asyncio.run(chat.ask("hi"))
    asked.answers = {}
    asyncio.run(chat.ask("hi"))

    assert asked[:2] == ["main", "quick"] and asked[2:] == ["quick"]
    assert model_roles.why_failed("default", "one/main") is None


def test_a_resumed_chat_keeps_its_model_and_its_roles_fallbacks(asked):
    _roles(default="one/main", fast={"model": "two/quick", "fallback": ["one/spare"]})
    first = _chat("fast")
    asyncio.run(first.ask("hi"))
    name = first.cfg.session_file.parent.name
    asked.answers = {"quick": _refused(400, CREDIT)}

    cfg = from_env(cwd=Path.cwd(), session=name)
    settled = run_assembly.settle(cfg, resumed=run_assembly.resume(cfg, None, None))
    asyncio.run(Conversation(settled.config, "S", registry=stock_registry().select(()),
                             context=ToolContext(cwd=Path.cwd())).ask("again"))

    assert asked == ["quick", "quick", "spare"]


def test_a_subagent_goes_on_to_its_roles_next_entry_and_the_next_one_starts_there(asked, tmp_path):
    _roles(default="one/main", worker={"model": "two/quick", "fallback": ["one/spare"], "effort": "low"})
    asked.answers = {"quick": _refused(400, CREDIT)}
    worker = tmp_path / ".js" / "etc" / "agents" / "subagents" / "worker"
    worker.mkdir(parents=True)
    (worker / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (worker / "01-prompt.md").write_text("WORK\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    context.config = _chat().cfg

    async def work():
        for _ in range(2):
            assert "done" in await subagents.task_async(tasks=["work"], agent_id="worker", context=context)

    asyncio.run(work())

    assert asked == ["quick", "spare", "spare"]


# --- nothing set ----------------------------------------------------------------

def test_with_nothing_set_a_prompt_says_so_and_nothing_is_asked(asked, capsys):
    assert cli.main(["-p", "hi"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and len(err.strip().splitlines()) == 1 and "js --login" in err

    # A chat on a model gets no title while tiny and smol are both unset.
    _roles(default="one/main")
    chat = _chat()
    chat.messages.append({"role": "user", "content": "add a blue bar"})
    chat.save()

    async def title():
        if (task := chat_title.after_turn(chat.cfg, chat.messages)) is not None:
            await task

    asyncio.run(title())
    assert asked == []


def test_what_ships_names_no_model():
    stock = json.loads(settings.PACKAGE_SETTINGS.read_text(encoding="utf-8"))
    values = {key: value for tab in stock.values() if isinstance(tab, dict) for section in tab.values()
              if isinstance(section, dict) for key, value in section.items() if key.endswith("MODEL") and key[0] != "_"}
    assert {value for key, value in values.items() if value} - {False} == {"default", "same"}
    assert stock["model"]["model"]["MODEL_ROLES"] == {}
    named = {yaml.safe_load(path.read_text(encoding="utf-8")).get("model")
             for path in paths.stock_agents_dir().rglob("agent.yaml")} - {None}
    assert named <= model_roles.BY_NAME.keys()
    assert not hasattr(providers.get_provider("deepseek"), "default_model")
