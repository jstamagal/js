import asyncio
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp import RequestError
from acp.schema import TextContentBlock

from js import acp_agent, acp_sessions, acp_turn, command_line, logins, memory, paths, session_store
from js.session_catalog import record_session_start


@pytest.fixture
def cached_models(tmp_path, monkeypatch):
    monkeypatch.setenv("JS_HOME", str(tmp_path / "profile"))
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", None)
    logins.cache_models("example", ["old", "new"])
    cwd = tmp_path / "project"
    cwd.mkdir()
    return cwd


def model_option(response):
    return response.config_options[0]


def model_values(response):
    return {option.value for option in model_option(response).options}


def test_model_choice_survives_cold_resume_and_switches(cached_models, monkeypatch):
    calls = []

    async def run_turn(**kwargs):
        calls.append(kwargs["options"])

    monkeypatch.setattr(acp_turn, "run_turn", run_turn)

    async def scenario():
        cwd = str(cached_models)
        first = acp_agent.Agent([])
        created = await first.new_session(cwd)
        session_id = created.session_id
        assert model_values(created) == {"configured", "example/old", "example/new"}
        with pytest.raises(RequestError):
            await first.set_config_option("model", session_id, "unlisted")
        await first.set_config_option("model", session_id, "example/old")

        second = acp_agent.Agent([])
        second.on_connect(SimpleNamespace())
        resumed = await second.resume_session(session_id, cwd)
        assert model_option(resumed).current_value == "example/old"
        prompt = [TextContentBlock(text="Hello")]
        await second.prompt(session_id, prompt)
        await second.set_config_option("model", session_id, "example/new")
        await second.prompt(session_id, prompt)
        await second.set_config_option("model", session_id, "configured")
        await second.prompt(session_id, prompt)
        assert calls == [["--model=example/old"], ["--model=example/new"], []]

        pinned = acp_agent.Agent(["-m", "example/old"])
        pinned.on_connect(SimpleNamespace())
        resumed = await pinned.resume_session(session_id, cwd)
        assert model_values(resumed) == {"example/old"}
        assert model_option(resumed).current_value == "example/old"
        with pytest.raises(RequestError):
            await pinned.set_config_option("model", session_id, "example/new")
        await pinned.prompt(session_id, prompt)
        assert calls[-1] == ["-m", "example/old"]

    asyncio.run(scenario())


@pytest.fixture
def plain_agent(cached_models):
    agent = paths.home() / "etc/agents/plain"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("description: plain\nkind: chat\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("You are plain.\n", encoding="utf-8")
    return agent


@pytest.fixture
def chat_on_others(cached_models, plain_agent, monkeypatch):
    """A chat that a terminal left on an agent, a model and an effort that are
    not the defaults: a call that opens it here, gives its options, picks
    ``picks``, prompts, and returns the options again with the turn's own."""
    home = paths.home()
    (home / "etc/auth").mkdir(parents=True, exist_ok=True)
    (home / "etc/auth/logins.toml").write_text(
        '["llama.cpp"]\nprovider_id = "llama.cpp"\nsdk_provider_id = "openai"\n'
        'provider_base_url = "http://127.0.0.1:9/v1"\nprovider_api_key = "x"\n', encoding="utf-8")
    logins.cache_models("llama.cpp", ["usual", "other"])
    (home / "settings.json").write_text('{"MODEL": "llama.cpp/usual", "EFFORT": "medium", "DEFAULT_AGENT": "slim"}', encoding="utf-8")

    def values(response):
        return {option.id: option.current_value for option in response.config_options}

    async def scenario(picks):
        turns = []

        async def run_turn(**kwargs):
            turns.append(command_line.parser().parse_args(kwargs["options"]))

        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        server = acp_agent.Agent([])
        server.on_connect(SimpleNamespace(session_update=AsyncMock()))
        session = (await server.new_session(str(cached_models))).session_id
        record = session_store.session_file_of(acp_sessions.marker(cached_models, session))
        record_session_start(record, cwd=cached_models, agent="plain", model="other", provider="llama.cpp")
        memory.persist_messages(record, [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hi"}],
                                stamp=memory.stamp_for("other", "llama.cpp", "high"))
        opened = values(await server.resume_session(session, str(cached_models)))
        shown = opened
        for key, value in picks.items():
            shown = values(await server.set_config_option(key, session, value))
        await server.prompt(session, [TextContentBlock(text="Hello")])
        return opened, shown, turns[0]

    return lambda **picks: asyncio.run(scenario(picks))


def test_the_options_of_a_chat_are_what_it_is_on(chat_on_others):
    opened, _, _ = chat_on_others()
    assert opened == {"agent": "plain", "model": "llama.cpp/other", "effort": "high"}


def test_a_default_picked_back_is_what_runs(chat_on_others):
    # The chat's own agent, model and effort go on in a turn that names none.
    _, shown, turn = chat_on_others(agent="configured", model="configured", effort="configured")
    assert set(shown.values()) == {"configured"}
    assert (turn.agent, turn.model, turn.reasoning) == ("slim", "llama.cpp/usual", "medium")


def test_a_chat_on_its_agents_default_model_stays_on_it_when_the_agent_changes(chat_on_others, plain_agent):
    (plain_agent / "agent.yaml").write_text("kind: chat\nmodel: llama.cpp/its-own\n", encoding="utf-8")
    _, _, turn = chat_on_others(model="configured", agent="configured")
    assert (turn.agent, turn.model) == ("slim", "llama.cpp/its-own")


def test_an_open_chat_a_terminal_put_on_another_agent_tells_the_client(cached_models, plain_agent, monkeypatch):
    sent = []

    async def session_update(session_id, update):
        sent.append(update)

    async def run_turn(**kwargs):
        pass

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        server = acp_agent.Agent([])
        server.on_connect(SimpleNamespace(session_update=session_update))
        session = (await server.new_session(str(cached_models))).session_id
        record = session_store.session_file_of(acp_sessions.marker(cached_models, session))
        record_session_start(record, cwd=cached_models, agent="plain")
        await server.prompt(session, [TextContentBlock(text="Hello")])

    asyncio.run(scenario())
    told = [option["currentValue"] for update in sent for option in update.get("configOptions", ()) if option["id"] == "agent"]
    assert told == ["plain"]


def test_a_chat_whose_picked_agent_is_gone_still_runs(cached_models, plain_agent, monkeypatch):
    turns = []

    async def run_turn(**kwargs):
        turns.append(kwargs["options"])

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        server = acp_agent.Agent([])
        server.on_connect(SimpleNamespace(session_update=AsyncMock()))
        session = (await server.new_session(str(cached_models))).session_id
        await server.set_config_option("agent", session, "plain")
        shutil.rmtree(plain_agent)
        await server.prompt(session, [TextContentBlock(text="Hello")])

    asyncio.run(scenario())
    assert turns == [[]]


def test_cache_discovery_obeys_session_isolation(cached_models, monkeypatch):
    async def scenario():
        (cached_models / ".js").mkdir()
        cwd = str(cached_models)
        assert model_values(await acp_agent.Agent(["--isolate"]).new_session(cwd)) == {"configured"}
        (cached_models / ".isolate").touch()
        assert model_values(await acp_agent.Agent([]).new_session(cwd)) == {"configured"}
        assert "example/new" in model_values(
            await acp_agent.Agent(["--no-isolate"]).new_session(cwd)
        )

    monkeypatch.setattr(paths, "_ISOLATE", None)
    asyncio.run(scenario())


def test_resumed_prompt_lock_is_held_until_cancellation_cleanup(cached_models, monkeypatch):
    monkeypatch.setenv("JS_ACP_STEER_TIMEOUT", "0")

    async def scenario():
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        async def run_turn(**kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        first, second = acp_agent.Agent([]), acp_agent.Agent([])
        first.on_connect(SimpleNamespace())
        second.on_connect(SimpleNamespace())
        cwd = str(cached_models)
        session_id = (await first.new_session(cwd)).session_id
        await second.resume_session(session_id, cwd)
        prompt = [TextContentBlock(text="Hello")]
        running = asyncio.create_task(first.prompt(session_id, prompt))
        try:
            await started.wait()
            with pytest.raises(RequestError):
                await second.prompt(session_id, prompt)
            await first.cancel(session_id)
            await cleaning.wait()
            with pytest.raises(RequestError):
                await second.prompt(session_id, prompt)
        finally:
            release.set()
            await first.cancel(session_id)
            await running
        assert running.result().stop_reason == "cancelled"

        async def complete(**kwargs):
            pass

        monkeypatch.setattr(acp_turn, "run_turn", complete)
        assert (await second.prompt(session_id, prompt)).stop_reason == "end_turn"

    asyncio.run(scenario())


async def _hold(steers, emit):
    """What a worker does at a cancel with a tool running: it stands still, and says so."""
    while not steers.holding:
        await asyncio.sleep(0.01)
    await emit({"type": "held"})
    steers.held.set()


def _steering(cached_models, monkeypatch, run_turn):
    """Two prompts to one session with a cancel between them, as a client
    steers: the response to each, and whether the first came while the turn ran."""
    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        sent = []

        async def session_update(session_id, update):
            sent.append(update)

        agent.on_connect(SimpleNamespace(session_update=session_update))
        session_id = (await agent.new_session(str(cached_models))).session_id
        first = asyncio.create_task(agent.prompt(session_id, [TextContentBlock(text="first")]))
        await asyncio.sleep(0.05)
        await agent.cancel(session_id)
        cancelled = (await first).stop_reason
        running = not agent.sessions[session_id].turn.done()
        second = await agent.prompt(session_id, [TextContentBlock(text="second")])
        return cancelled, running, second.stop_reason, sent

    return asyncio.run(scenario())


def test_a_prompt_after_a_cancel_steers_the_running_turn(cached_models, monkeypatch):
    turns = []

    async def run_turn(*, text, steers, emit, **kwargs):
        turns.append(text)
        await emit({"type": "text", "delta": "working "})
        await _hold(steers, emit)
        while not steers.waiting:
            await asyncio.sleep(0.01)
            await emit({"type": "text", "delta": "working "})
        turns.append([steer["steer"] for steer in steers.waiting])
        steers._taken(1)
        await emit({"type": "text", "delta": "steered"})

    cancelled, running, second, sent = _steering(cached_models, monkeypatch, run_turn)
    assert (cancelled, running, second) == ("cancelled", True, "end_turn")
    assert turns == ["first", ["second"]]
    # What the turn said between the two requests reaches the client with the second.
    assert sent[-1]["content"]["text"] == "steered"
    assert {update["content"]["text"] for update in sent[:-1]} == {"working "}


def test_a_steer_the_turn_did_not_take_is_the_next_turn(cached_models, monkeypatch):
    turns = []

    async def run_turn(*, text, steers, emit, **kwargs):
        turns.append(text)
        if text == "first":
            await _hold(steers, emit)
            while not steers.waiting:
                await asyncio.sleep(0.01)

    assert _steering(cached_models, monkeypatch, run_turn)[1:3] == (True, "end_turn")
    assert turns == ["first", "second"]


def test_a_cancel_no_prompt_follows_ends_the_turn(cached_models, monkeypatch):
    monkeypatch.setenv("JS_ACP_STEER_TIMEOUT", "1")
    ended = []

    async def run_turn(*, steers, emit, **kwargs):
        try:
            await _hold(steers, emit)
            await asyncio.Future()
        finally:
            ended.append(True)

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        agent.on_connect(SimpleNamespace())
        session_id = (await agent.new_session(str(cached_models))).session_id
        first = asyncio.create_task(agent.prompt(session_id, [TextContentBlock(text="first")]))
        await asyncio.sleep(0.05)
        await agent.cancel(session_id)
        assert (await first).stop_reason == "cancelled"
        assert not ended
        await asyncio.sleep(1.2)
        assert ended

    asyncio.run(scenario())


def test_a_cancel_whose_turn_ended_does_not_end_the_next_turn(cached_models, monkeypatch):
    monkeypatch.setenv("JS_ACP_STEER_TIMEOUT", "1")
    finish_first = asyncio.Event()
    finished = []

    async def run_turn(*, text, steers, emit, **kwargs):
        if text == "first":
            await _hold(steers, emit)
            await finish_first.wait()
        else:
            # Past the first turn's cancel timer.
            await asyncio.sleep(1.3)
        finished.append(text)

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        agent.on_connect(SimpleNamespace())
        session_id = (await agent.new_session(str(cached_models))).session_id
        first = asyncio.create_task(agent.prompt(session_id, [TextContentBlock(text="first")]))
        await asyncio.sleep(0.05)
        await agent.cancel(session_id)
        assert (await first).stop_reason == "cancelled"
        turn = agent.sessions[session_id].turn
        finish_first.set()
        await asyncio.wait_for(asyncio.shield(turn), 10)
        second = await agent.prompt(session_id, [TextContentBlock(text="second")])
        assert second.stop_reason == "end_turn"

    asyncio.run(scenario())
    assert finished == ["first", "second"]


def test_a_session_whose_cancelled_turn_has_ended_can_be_resumed(cached_models, monkeypatch):
    monkeypatch.setenv("JS_ACP_STEER_TIMEOUT", "30")
    finish = asyncio.Event()

    async def run_turn(*, steers, emit, **kwargs):
        await _hold(steers, emit)
        await finish.wait()

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        agent.on_connect(SimpleNamespace())
        session_id = (await agent.new_session(str(cached_models))).session_id
        first = asyncio.create_task(agent.prompt(session_id, [TextContentBlock(text="first")]))
        await asyncio.sleep(0.05)
        await agent.cancel(session_id)
        assert (await first).stop_reason == "cancelled"
        turn = agent.sessions[session_id].turn
        finish.set()
        await asyncio.wait_for(asyncio.shield(turn), 10)
        await agent.resume_session(session_id, str(cached_models))

    asyncio.run(scenario())


def test_an_image_in_a_prompt_is_a_file_the_turn_attaches(cached_models, monkeypatch):
    from acp.schema import ImageContentBlock

    seen = []

    async def run_turn(*, text, files, **kwargs):
        seen.append((text, [open(path, "rb").read() for path in files]))

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        agent.on_connect(SimpleNamespace())
        assert (await agent.initialize(1))["agentCapabilities"]["promptCapabilities"]["image"]
        session_id = (await agent.new_session(str(cached_models))).session_id
        image = ImageContentBlock(type="image", data="aW1hZ2U=", mime_type="image/png")
        await agent.prompt(session_id, [TextContentBlock(text="look"), image])
        await agent.prompt(session_id, [image])

    asyncio.run(scenario())
    assert seen == [("look", [b"image"]), ("", [b"image"])]


def test_a_cancel_right_after_the_steer_stops_the_steer(cached_models, monkeypatch):
    ran = []

    async def run_turn(*, steers, emit, **_):
        while not steers.holding:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        while steers.holding:
            steers.held.set()
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        if not steers.holding:
            ran.append("second")

    async def scenario():
        monkeypatch.setattr(acp_turn, "run_turn", run_turn)
        agent = acp_agent.Agent([])
        agent.on_connect(SimpleNamespace(session_update=AsyncMock()))
        session = (await agent.new_session(str(cached_models))).session_id
        first = asyncio.create_task(agent.prompt(session, [TextContentBlock(text="first")]))
        await asyncio.sleep(0.05)
        stopping = asyncio.create_task(agent.cancel(session))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(agent.prompt(session, [TextContentBlock(text="second")]))
        await asyncio.sleep(0.02)
        await agent.cancel(session)
        await stopping
        async with asyncio.timeout(10):
            return (await first).stop_reason, (await second).stop_reason

    assert asyncio.run(scenario()) == ("cancelled", "cancelled")
    assert ran == []
