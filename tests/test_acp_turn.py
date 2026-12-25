"""The ACP worker uses the headless entry point and its runtime approval gate."""

import asyncio
import json
import os
import queue
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from acp import RequestError, schema as acp
from test_acp_stdio import acp_provider as acp_provider, model_server

from js import acp_agent, acp_turn, headless, history_record, memory


def test_steers_during_worker_attach_arrive_once_in_order():
    async def run():
        steers = acp_turn.TurnInput()
        draining = asyncio.Event()
        release = asyncio.Event()
        received = []

        class Stream:
            def write(self, line):
                received.append(json.loads(line))

            async def drain(self):
                if len(received) == 1:
                    draining.set()
                    await release.wait()

        await steers.steer("first", ["a.txt"])
        async with asyncio.timeout(5):
            attach = asyncio.create_task(steers._attach(Stream()))
            try:
                await draining.wait()
                await steers.steer("second", ["b.txt"])
            finally:
                release.set()
                await attach
        await steers.steer("third")
        assert [(each["steer"], each["files"]) for each in received] == [
            ("first", ["a.txt"]), ("second", ["b.txt"]), ("third", [])]
        steers._taken(2)
        assert steers.take_waiting()[:2] == ("third", [])

    asyncio.run(run())


def test_saved_literal_prompt_and_runtime_denial(tmp_path, monkeypatch, acp_provider):
    base_url, requests = acp_provider
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "profile"
    agent = home / "etc" / "agents" / "defaultagent"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools:\n  - read:eager\n")
    (agent / "prompt.md").write_text("Read the requested file.")
    marker = "private-file-content-not-in-model-request"
    (workspace / "workspace-note.txt").write_text(marker)
    for key in tuple(os.environ):
        if key.startswith("JS_"):
            monkeypatch.delenv(key)
    for key, value in {
        "JS_HOME": str(home), "JS_PROVIDER": "llama.cpp", "JS_BASE_URL": base_url,
        "JS_API_KEY": "fixture", "JS_MODEL": "acp-fixture", "NO_PROXY": "127.0.0.1",
    }.items():
        monkeypatch.setenv(key, value)
    session_id = uuid4().hex
    output, approvals = [], []
    text = "--no-save @workspace-note.txt\n!{sh false}\r\n" + "word " * 100

    async def emit(event):
        output.append(event)

    async def deny(call):
        approvals.append(call)
        return "Permission denied by test"

    async def run():
        for prompt in (text, "Recall the previous request."):
            async with asyncio.timeout(20):
                await acp_turn.run_turn(cwd=workspace, session_id=session_id, text=prompt,
                                       options=[], mcp_servers={}, emit=emit, approve=deny)

    asyncio.run(run())
    assert len(approvals) == 1
    assert approvals[0]["name"] == "read"
    assert json.loads(approvals[0]["arguments"]) == {"file_path": "workspace-note.txt"}
    assert any("Permission denied by test" in str(message) for message in requests[1][1]["messages"])
    for _, request in requests:
        assert marker not in str(request)
        assert any(message.get("content") == text for message in request["messages"])
    starts = [event for event in output if event["type"] == "start"]
    assert [event["resumed"] for event in starts] == [False, True]
    assert starts[0]["file"] == starts[1]["file"]
    assert Path(starts[0]["file"]).parent.name == session_id


def test_a_steer_joins_the_conversation_at_the_tool_boundary(tmp_path, monkeypatch, acp_provider):
    base_url, requests = acp_provider
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "profile"
    agent = home / "etc" / "agents" / "defaultagent"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools:\n  - read:eager\n")
    (agent / "prompt.md").write_text("Read the requested file.")
    (workspace / "workspace-note.txt").write_text("note")
    for key in tuple(os.environ):
        if key.startswith("JS_"):
            monkeypatch.delenv(key)
    for key, value in {
        "JS_HOME": str(home), "JS_PROVIDER": "llama.cpp", "JS_BASE_URL": base_url,
        "JS_API_KEY": "fixture", "JS_MODEL": "acp-fixture", "NO_PROXY": "127.0.0.1",
    }.items():
        monkeypatch.setenv(key, value)
    steers = acp_turn.TurnInput()
    output = []

    async def emit(event):
        output.append(event)

    async def allow_and_steer(call):
        # Sent while the tool waits on its approval: ahead of the tool boundary.
        await steers.steer("and say it twice")
        return None

    async def run():
        async with asyncio.timeout(20):
            await acp_turn.run_turn(cwd=workspace, session_id=uuid4().hex, text="read the note", options=[],
                                   mcp_servers={}, emit=emit, approve=allow_and_steer, steers=steers)

    asyncio.run(run())
    assert steers.waiting == []
    messages = requests[1][1]["messages"]
    assert [message["role"] for message in messages[-2:]] == ["tool", "user"]
    assert messages[-1]["content"] == "and say it twice"
    assert not any(event["type"] == "steered" for event in output)
    saved = Path(next(event["file"] for event in output if event["type"] == "start"))
    steer = next(message for message in memory.load_replay_messages(saved) if message["content"] == "and say it twice")
    assert not history_record.opens_turn(steer)


@pytest.mark.parametrize("word", ["HALT", "LOOP"])
def test_a_startup_control_word_ends_the_turn_normally(tmp_path, monkeypatch, acp_provider, word):
    base_url, requests = acp_provider
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "profile"
    agent = home / "etc" / "agents" / "defaultagent"
    agent.mkdir(parents=True)
    (agent / "prompt.md").write_text("Answer.")
    runs = tmp_path / "runs"
    (agent / "1-user.md").write_text(f"!{{sh echo x >> '{runs}'}}\n%%{word}%%\n")
    for key in tuple(os.environ):
        if key.startswith("JS_"):
            monkeypatch.delenv(key)
    for key, value in {
        "JS_HOME": str(home), "JS_PROVIDER": "llama.cpp", "JS_BASE_URL": base_url,
        "JS_API_KEY": "fixture", "JS_MODEL": "acp-fixture", "NO_PROXY": "127.0.0.1",
    }.items():
        monkeypatch.setenv(key, value)
    output = []

    async def emit(event):
        output.append(event)

    async def run():
        async with asyncio.timeout(20):
            await acp_turn.run_turn(cwd=workspace, session_id=uuid4().hex, text="question",
                                   options=[], mcp_servers={}, emit=emit)

    asyncio.run(run())
    assert output[-1]["type"] == "end"
    assert output[-1]["ok"] is True
    # The control word ended the run inside the worker: no repeat of it ran.
    assert len(runs.read_text().splitlines()) == 1
    assert requests == []


@pytest.mark.parametrize("stdout, diagnostic", [
    ("garbage", None),
    ('{"type":"error","message":"model failed"}', "model failed"),
    ("", "worker stderr"),
])
def test_worker_errors(tmp_path, monkeypatch, stdout, diagnostic):
    _replace_worker(monkeypatch, f"""
import sys
sys.stdin.readline()
sys.stdout.write({stdout + chr(10) if stdout else ""!r})
print("worker stderr", file=sys.stderr)
sys.exit(2)
""")

    async def emit(event):
        pass

    with pytest.raises(acp_turn.TurnError) as failed:
        asyncio.run(acp_turn.run_turn(cwd=tmp_path, session_id="session", text="question",
                                     options=[], mcp_servers={}, emit=emit))
    if diagnostic is None:  # The stream itself could not be read.
        assert isinstance(failed.value.__cause__, ValueError)
    else:
        assert diagnostic in str(failed.value)


def test_cancellation_stops_worker_and_detached_child(tmp_path, monkeypatch):
    _replace_worker(monkeypatch, """
import json, os, subprocess, sys, time
sys.stdin.readline()
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                         start_new_session=True)
print(json.dumps({"type": "start", "worker": os.getpid(), "child": child.pid}), flush=True)
time.sleep(60)
""")

    async def run():
        ready = asyncio.Future()

        async def emit(event):
            ready.set_result(event)

        async with asyncio.timeout(5):
            turn = asyncio.create_task(acp_turn.run_turn(
                cwd=tmp_path, session_id="session", text="question",
                options=[], mcp_servers={}, emit=emit,
            ))
            pids = await ready
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            assert _process_state(pids["worker"]) is None
            while _process_state(pids["child"]) not in (None, "Z"):
                await asyncio.sleep(0.01)

    asyncio.run(run())


def _process_state(pid):
    """The state letter /proc gives ``pid`` (Z for a zombie), or None when it is
    gone. A process can vanish between the lookup and the read; /proc then says
    ESRCH, which is gone too."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


def _replace_worker(monkeypatch, script):
    launch = asyncio.create_subprocess_exec

    async def start(*args, **kwargs):
        return await launch(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)


def test_cancellation_closes_pending_approval_pipe(tmp_path, monkeypatch):
    _replace_worker(monkeypatch, """
import json, signal, sys
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
assert json.loads(sys.stdin.readline())["approval"]
print(json.dumps({"type": "approval", "call": {"name": "read"}}), flush=True)
assert sys.stdin.readline() == ""
Path("approval-pipe-closed").touch()
""")

    async def run():
        ready = asyncio.Event()

        async def emit(event):
            pytest.fail(f"Private worker event escaped: {event}")

        async def approve(call):
            ready.set()
            await asyncio.Future()

        async with asyncio.timeout(5):
            turn = asyncio.create_task(acp_turn.run_turn(
                cwd=tmp_path, session_id="session", text="question",
                options=[], mcp_servers={}, emit=emit, approve=approve,
            ))
            await ready.wait()
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn

    asyncio.run(run())
    assert (tmp_path / "approval-pipe-closed").is_file()


def test_an_answer_reaches_the_call_it_was_given_for(monkeypatch):
    asked, answers = queue.Queue(), queue.Queue()
    stream = SimpleNamespace(emit=lambda _kind, **question: asked.put(question))
    monkeypatch.setattr(headless, "active", stream)
    client = acp_turn._Client()
    reader = threading.Thread(target=client.read, args=(iter(answers.get, None),), daemon=True)
    reader.start()

    def ask(*names):
        """The calls ``names``, asked for at the same time, and what each was told."""
        told = {}
        calls = [threading.Thread(target=lambda name=name: told.update({name: client._ask({"name": name})}), daemon=True)
                 for name in names]
        for call in calls:
            call.start()
        return told, calls, {(each := asked.get(timeout=5))["call"]["name"]: each for _ in names}

    # Which of the two waits first is chance, so more than once.
    for order in [("run", "refuse"), ("refuse", "run")] * 20:
        told, calls, questions = ask("run", "refuse")
        for name in order:
            answers.put(json.dumps({"id": questions[name].get("id"), "refusal": "no" if name == "refuse" else None}))
        for call in calls:
            call.join(5)
        assert told == {"run": None, "refuse": "no"}

    told, calls, _ = ask("one", "two")
    answers.put(None)
    for call in calls:
        call.join(5)
    assert set(told) == {"one", "two"}
    assert all(told.values())


def test_a_worker_that_dies_with_a_question_open_fails_the_turn(tmp_path, monkeypatch):
    _replace_worker(monkeypatch, """
import json
print(json.dumps({"type": "approval", "id": 1, "call": {"name": "read"}}), flush=True)
raise SystemExit(3)
""")

    async def nothing(_):
        await asyncio.Future()

    async def run():
        async with asyncio.timeout(10):
            await acp_turn.run_turn(cwd=tmp_path, session_id="session", text="question",
                                    options=[], mcp_servers={}, emit=nothing, approve=nothing)

    with pytest.raises(acp_turn.TurnError):
        asyncio.run(run())


@pytest.mark.parametrize(("incomplete", "expected"), [
    ("max_output_tokens", "max_tokens"),
    ("content_filter", "refusal"),
    ("server_error", None),
])
def test_headless_stop_reason(capsys, incomplete, expected):
    def run():
        headless.active.runtime_event("turn_end", {
            "reason": "incomplete", "incomplete_reason": incomplete,
        })
        return 0

    assert headless.json_run(run) == 0
    end = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert end.get("stop_reason") == expected


def _workspace(tmp_path, monkeypatch, base_url, tools="read:eager"):
    """A project with a note in it and a js home whose agent has ``tools``."""
    workspace, home = tmp_path / "workspace", tmp_path / "profile"
    workspace.mkdir()
    agent = home / "etc" / "agents" / "defaultagent"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text(f"tools:\n  - {tools}\n")
    (agent / "prompt.md").write_text("Read the requested file.")
    (workspace / "workspace-note.txt").write_text("note")
    for key in tuple(os.environ):
        if key.startswith("JS_"):
            monkeypatch.delenv(key)
    for key, value in {
        "JS_HOME": str(home), "JS_PROVIDER": "llama.cpp", "JS_BASE_URL": base_url,
        "JS_API_KEY": "fixture", "JS_MODEL": "acp-fixture", "NO_PROXY": "127.0.0.1",
        "JS_MODEL_CATALOG_AUTO_REFRESH": "off",
    }.items():
        monkeypatch.setenv(key, value)
    return workspace


class _Client:
    """The client's half of a connection: it allows every tool call, after
    ``on_permission``, and keeps what it is told, read as the protocol has it."""

    def __init__(self, on_permission=None):
        self.updates, self.on_permission = [], on_permission

    async def session_update(self, session_id, update):
        self.updates.append(acp.SessionNotification.model_validate({"sessionId": session_id, "update": update}).update)

    async def request_permission(self, **kwargs):
        if self.on_permission is not None:
            await self.on_permission()
        return acp.RequestPermissionResponse(outcome=acp.AllowedOutcome(outcome="selected", option_id="allow"))


def _said(text):
    return [acp.TextContentBlock(type="text", text=text)]


def test_a_cancelled_turn_starts_nothing_more_and_a_prompt_goes_on_from_it(tmp_path, monkeypatch, acp_provider):
    base_url, requests = acp_provider
    workspace = _workspace(tmp_path, monkeypatch, base_url)

    async def run():
        agent = acp_agent.Agent([])
        session = (await agent.new_session(str(workspace))).session_id
        agent.on_connect(client := _Client(lambda: agent.cancel(session)))
        async with asyncio.timeout(30):
            stopped = await agent.prompt(session, _said("read the note"))
            await asyncio.sleep(1)
            asked = len(requests)
            client.on_permission = None
            after = await agent.prompt(session, _said("say it twice"))
        return stopped.stop_reason, asked, after.stop_reason

    assert asyncio.run(run()) == ("cancelled", 1, "end_turn")
    # Neither prompt is lost: the one the cancel was for, and the one after it.
    said = [str(message["content"]) for message in requests[1][1]["messages"] if message["role"] == "user"]
    assert [any(text in each for each in said) for text in ("read the note", "say it twice")] == [True, True]


def _call(name, **arguments):
    return {"tool_calls": [{"index": 0, "id": f"call_{uuid4().hex}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}, "tool_calls"


def _script(*main, worker=()):
    """The model's replies in order: ``main``'s for the user's chat, and
    ``worker``'s for the chat of a subagent, whose task says HELPER."""
    def reply(body, _number):
        helper = "HELPER" in str(next(each for each in body["messages"] if each["role"] == "user"))
        said = sum(message["role"] == "assistant" for message in body["messages"])
        return (worker if helper else main)[said]
    return reply


def _drive(workspace, text, capabilities=None):
    """The updates of a prompt that says ``text``, to a client with ``capabilities``."""
    async def run():
        agent = acp_agent.Agent([])
        await agent.initialize(1, acp.ClientCapabilities.model_validate(capabilities or {}))
        session = (await agent.new_session(str(workspace))).session_id
        agent.on_connect(client := _Client())
        async with asyncio.timeout(30):
            await agent.prompt(session, _said(text))
        return client.updates
    return asyncio.run(run())


def test_a_call_ends_with_the_change_it_made_and_the_code_its_command_ended_with(tmp_path, monkeypatch):
    replies = _script(_call("patch", file_path="workspace-note.txt", old_string="note", new_string="letter"),
                      _call("shell", command="echo said; exit 3"), ({"content": "Done."}, "stop"))
    with model_server(replies) as (base_url, _):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "patch:eager\n  - shell:eager")
        updates = _drive(workspace, "change it")
    edit, command = [each for each in updates if getattr(each, "status", None) in ("completed", "failed")]
    diff, = edit.content
    assert (edit.status, diff.path, diff.old_text, diff.new_text) == (
        "completed", str(workspace / "workspace-note.txt"), "note", "letter")
    assert (command.status, command.raw_output) == ("failed", {"output": "said\n", "exitCode": 3})


def test_a_subagent_s_calls_end_as_they_went_and_each_reply_is_a_message(tmp_path, monkeypatch):
    replies = _script(_call("task", tasks=["HELPER, look"], agent_id="look"), ({"content": "It looks."}, "stop"),
                      ({"content": "It looked."}, "stop"),
                      worker=(_call("shell", command="sleep 1; echo looked"), ({"content": "Seen."}, "stop")))
    with model_server(replies) as (base_url, _):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "task:eager")
        updates = _drive(workspace, "have it looked at")
    # The row of the `task` call is open until its subagent is done.
    assert [(each.kind, each.status) for each in updates if isinstance(each, acp.ToolCallStart)] == [
        ("other", "pending"), ("execute", "pending")]
    task, command = [each.tool_call_id for each in updates if isinstance(each, acp.ToolCallStart)]
    assert [(each.tool_call_id, each.status) for each in updates
            if getattr(each, "status", None) in ("completed", "failed")] == [(command, "completed"), (task, "completed")]
    said = {}
    for each in updates:
        if isinstance(each, acp.AgentMessageChunk):
            said[each.message_id] = said.get(each.message_id, "") + each.content.text
    assert list(said.values()) == ["It looks.", "It looked."]


def test_a_cancel_holds_a_subagent_and_a_steer_lets_it_finish(tmp_path, monkeypatch):
    cancelled = threading.Event()
    script = _script(_call("task", tasks=["HELPER, work"], agent_id="do"), ({"content": "It works."}, "stop"),
                     *[({"content": "Going on."}, "stop")] * 4,
                     worker=(_call("shell", command="touch one; sleep 0.5"), _call("shell", command="touch two"),
                             *[({"content": "Worked."}, "stop")] * 2))

    def reply(body, number):
        # The user's model is writing when the cancel comes.
        if "HELPER" not in str(body["messages"][1]) and body["messages"][-1]["role"] == "tool":
            cancelled.wait(20)
        return script(body, number)

    with model_server(reply) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "task:eager")
        one, two = workspace / "one", workspace / "two"

        async def run():
            agent = acp_agent.Agent([])
            agent.on_connect(_Client())
            session = (await agent.new_session(str(workspace))).session_id
            async with asyncio.timeout(60):
                turn = asyncio.create_task(agent.prompt(session, _said("have it done")))
                while not one.exists():
                    await asyncio.sleep(0.02)
                await agent.cancel(session)
                cancelled.set()
                await turn
                await asyncio.sleep(1.2)
                held = not two.exists(), len(requests)
                await agent.prompt(session, _said("go on"))
            return held

        held, asked = asyncio.run(run())
        # Its first call ended in that time, and the model was not asked for its next.
        assert held
        assert asked == 3
        assert two.exists()


@pytest.mark.parametrize("prompt, runs, seen", [("and this", "sleep 60", "and this"), ("/stats", "sleep 1; echo whole", "whole")])
def test_a_prompt_for_the_model_ends_the_wait_for_a_command_and_one_js_answers_does_not(
        tmp_path, monkeypatch, prompt, runs, seen):
    replies = _script(_call("shell", command=f"touch one; {runs}", timeout=60), ({"content": "Read."}, "stop"))
    with model_server(replies) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "shell:eager")

        async def run():
            agent = acp_agent.Agent([])
            agent.on_connect(_Client())
            session = (await agent.new_session(str(workspace))).session_id
            async with asyncio.timeout(30):
                turn = asyncio.create_task(agent.prompt(session, _said("run it")))
                while not (workspace / "one").exists():
                    await asyncio.sleep(0.02)
                await agent.cancel(session)
                await turn
                await agent.prompt(session, _said(prompt))

        asyncio.run(run())
    assert seen in str(requests[1][1]["messages"][-1]["content"])


def test_a_client_with_terminals_and_subagents_is_told_a_commands_output_and_whose_sessions_a_task_started(
        tmp_path, monkeypatch):
    replies = _script(_call("shell", command="echo one; sleep 1; echo two; exit 3"),
                      _call("task", tasks=["HELPER, look"], agent_id="look"), ({"content": "It looks."}, "stop"),
                      ({"content": "It looked."}, "stop"), worker=(({"content": "Seen."}, "stop"),))
    with model_server(replies) as (base_url, _):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "task:eager\n  - shell:eager")
        updates = _drive(workspace, "look", {"subagents": {}, "_meta": {"terminal_output": True}})
    command, task = [each for each in updates if isinstance(each, acp.ToolCallStart)]
    terminal = command.field_meta["terminal_info"]["terminal_id"]
    assert [each.terminal_id for each in command.content] == [terminal]
    told = [each.field_meta for each in updates if isinstance(each, acp.ToolCallProgress) and each.field_meta]
    assert "".join(each["terminal_output"]["data"] for each in told) == "one\ntwo\n"
    assert told[-1]["terminal_exit"] == {"terminal_id": terminal, "exit_code": 3}
    child, = {each.session_id for each in updates if isinstance(each, acp.SessionUpdateSubagentUpdate)}
    done = [each for each in updates if getattr(each, "tool_call_id", None) == task.tool_call_id][-1]
    assert [each.session_id for each in done.content if each.type == "session"] == [child]


def test_a_failed_turn_tells_its_message_and_no_null(tmp_path, monkeypatch):
    with model_server(lambda _body, _number: None) as (base_url, _):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        with pytest.raises(RequestError) as failed:
            _drive(workspace, "fail")
    assert set(failed.value.to_error_obj()) == {"code", "message"}
