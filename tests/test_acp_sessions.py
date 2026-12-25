"""The saved chats an ACP client lists, opens, closes and deletes."""

import asyncio
import shutil

import pytest
from acp import RequestError, schema as acp
from test_acp_stdio import model_server
from test_acp_turn import _call, _Client, _said, _script, _workspace
from test_read_only_chat import _hold, _release

from js import (
    acp_agent,
    acp_sessions,
    memory,
    messages as msgs,
    paths,
    session_catalog,
    session_store,
)


def _agent():
    agent = acp_agent.Agent([])
    agent.on_connect(client := _Client())
    return agent, client


def test_a_client_that_starts_anew_gets_the_whole_chat_back(tmp_path, monkeypatch):
    replies = _script(_call("read", file_path="workspace-note.txt"), ({"content": "It says note."}, "stop"))
    with model_server(replies) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)

        async def run():
            first, _ = _agent()
            session = (await first.new_session(str(workspace))).session_id
            await first.prompt(session, _said("what is in the note?"))
            second, client = _agent()
            listed = (await second.list_sessions(str(workspace))).sessions
            await second.load_session(session, str(workspace))
            replayed = list(client.updates)
            await second.delete_session(session)
            return session, listed, replayed, (await second.list_sessions()).sessions

        session, listed, replayed, left = asyncio.run(run())
    assert [(each.session_id, each.title) for each in listed] == [(session, "what is in the note?")]
    assert [type(each) for each in replayed] == [
        acp.UserMessageChunk, acp.ToolCallStart, acp.ToolCallProgress, acp.AgentMessageChunk]
    assert (replayed[0].content.text, replayed[2].status, replayed[3].content.text) == (
        "what is in the note?", "completed", "It says note.")
    # What js adds under `_meta` is for a client that asked for it.
    assert [each.field_meta for each in (*listed, *replayed)] == [None] * 5
    assert left == []
    # Off the client's list, not off the disk.
    assert (session_store.project_folder(workspace) / session / "session.jsonl").exists()


def test_a_session_nothing_was_said_in_leaves_nothing_when_deleted(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path, monkeypatch, "http://127.0.0.1:9/v1")

    async def run():
        agent, _ = _agent()
        session = (await agent.new_session(str(workspace))).session_id
        await agent.set_config_option("effort", session, "low")
        await agent.delete_session(session)

    asyncio.run(run())
    assert list(session_store.project_folder(workspace).iterdir()) == []


def test_closing_a_session_ends_its_turn(tmp_path, monkeypatch):
    with model_server(_script(_call("shell", command="sleep 30"))) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "shell:eager")

        async def run():
            agent, client = _agent()
            session = (await agent.new_session(str(workspace))).session_id
            turn = asyncio.create_task(agent.prompt(session, _said("wait")))
            while not any(getattr(each, "status", None) == "in_progress" for each in client.updates):
                await asyncio.sleep(0.05)
            async with asyncio.timeout(10):
                await agent.close_session(session)
                await agent.close_session(session)
                return (await turn).stop_reason

        assert asyncio.run(run()) == "cancelled"


def test_a_fork_knows_the_chat_and_leaves_it_alone(tmp_path, monkeypatch):
    with model_server(lambda _body, number: ({"content": f"Reply {number}."}, "stop")) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)

        async def run():
            agent, _ = _agent()
            source = (await agent.new_session(str(workspace))).session_id
            await agent.prompt(source, _said("first"))
            fork = (await agent.fork_session(source, str(workspace))).session_id
            await agent.prompt(fork, _said("in the fork"))
            await agent.prompt(source, _said("in the source"))

        asyncio.run(run())
    said = [[str(each["content"]) for each in body["messages"] if each["role"] == "user"] for _, body in requests]
    assert [len(each) for each in said] == [1, 2, 2]
    assert "first" in said[1][0] and "in the fork" in said[1][1] and "in the source" in said[2][1]


@pytest.mark.parametrize("mark, said", [("rollback_to:1", ["first"]), ("session_reset", [])])
def test_a_fork_leaves_out_what_the_chat_took_back(tmp_path, mark, said):
    chat = session_store.claim(paths.sessions_root() / "-p", "repl")
    for content in ("first", "second"):
        memory.append_message(chat, {"role": "user", "content": content})
    memory.append_mark(chat, mark)
    acp_sessions.fork(chat.parent, tmp_path / "copy", tmp_path)
    assert [each["content"] for each in memory.load_replay_messages(tmp_path / "copy/session.jsonl")] == said


def test_a_replayed_call_through_tool_discovery_is_the_tool_it_ran(tmp_path, monkeypatch):
    replies = _script(_call("tool_discovery", load="read"),
                      _call("tool_discovery", call="read", arguments={"file_path": "workspace-note.txt"}),
                      ({"content": "It says note."}, "stop"))
    with model_server(replies) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "read:lazy")

        async def run():
            first, live = _agent()
            session = (await first.new_session(str(workspace))).session_id
            await first.prompt(session, _said("what is in the note?"))
            second, client = _agent()
            await second.load_session(session, str(workspace))
            return [[each.title for each in told.updates if isinstance(each, acp.ToolCallStart)]
                    for told in (live, client)]

        live, replayed = asyncio.run(run())
    assert replayed == live


def test_a_fork_has_the_files_its_history_names(tmp_path, monkeypatch):
    replies = _script(_call("shell", command="seq 1 300000"), ({"content": "Long."}, "stop"))
    with model_server(replies) as (base_url, _requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "shell:eager")

        async def run():
            agent, _ = _agent()
            source = (await agent.new_session(str(workspace))).session_id
            image = acp.ImageContentBlock(type="image", mime_type="image/png", data="iVBORw0KGgo=")
            await agent.prompt(source, [*_said("count"), image])
            return source, (await agent.fork_session(source, str(workspace))).session_id

        source, fork = [session_store.project_folder(workspace) / each for each in asyncio.run(run())]
    for folder in ("attachments", paths.TOOL_RESULTS_DIR):
        named = [each.name for each in (source / folder).iterdir()]
        assert named
        assert [each.name for each in (fork / folder).iterdir()] == named
    assert f"{source}/" not in (fork / "session.jsonl").read_text()


def test_chats_of_the_same_name_in_two_projects_are_two_sessions(tmp_path, monkeypatch):
    with model_server(lambda _body, number: ({"content": f"Reply {number}."}, "stop")) as (base_url, requests):
        first = _workspace(tmp_path, monkeypatch, base_url)
        second = tmp_path / "second"
        second.mkdir()

        async def run():
            agent, _ = _agent()
            for project in (first, second):
                made = (await agent.new_session(str(project))).session_id
                await agent.prompt(made, _said(f"in {project.name}"))
                folder = session_store.project_folder(project)
                shutil.move(folder / made, folder / "repl-2026-01-01-10-00")
            agent, _ = _agent()
            ids = {each.cwd: each.session_id for each in (await agent.list_sessions()).sessions}
            for project in (first, second):
                await agent.load_session(ids[str(project)], str(project))
            await agent.prompt(ids[str(first)], _said("more"))
            # One that is open here, and one that is not.
            await agent.delete_session(ids[str(first)])
            left = [[each.cwd for each in (await agent.list_sessions()).sessions]]
            with pytest.raises(RequestError):
                await agent.load_session(ids[str(second)], str(first))
            agent, _ = _agent()
            await agent.delete_session(ids[str(second)])
            return [*left, (await agent.list_sessions()).sessions]

        assert asyncio.run(run()) == [[str(second)], []]
    history = str(requests[-1][1]["messages"])
    assert "in workspace" in history
    assert "in second" not in history


def test_a_chat_that_went_on_in_another_folder_goes_on_there(tmp_path, monkeypatch):
    with model_server(lambda _body, number: ({"content": f"Reply {number}."}, "stop")) as (base_url, requests):
        first = _workspace(tmp_path, monkeypatch, base_url)
        second = tmp_path / "second"
        second.mkdir()

        async def run():
            agent, _ = _agent()
            made = (await agent.new_session(str(first))).session_id
            await agent.prompt(made, _said("begun here"))
            record = session_store.session_file_of(session_store.project_folder(first) / made)
            session_catalog.record_session_start(record, cwd=second, agent="defaultagent", mode="repl")
            agent, _ = _agent()
            [chat] = (await agent.list_sessions()).sessions
            await agent.load_session(chat.session_id, chat.cwd)
            await agent.prompt(chat.session_id, _said("and there"))
            return chat.cwd, len((await agent.list_sessions()).sessions)

        assert asyncio.run(run()) == (str(second), 1)
    assert "begun here" in str(requests[-1][1]["messages"])


def test_a_prompt_to_a_chat_another_js_has_open_is_answered_in_a_copy(tmp_path, monkeypatch):
    with model_server(lambda _body, number: ({"content": f"Reply {number}."}, "stop")) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)

        async def run():
            agent, client = _agent()
            session = (await agent.new_session(str(workspace))).session_id
            await agent.prompt(session, _said("first"))
            chat = session_store.project_folder(workspace) / session
            session_catalog.record_session_start(chat / "session.jsonl", cwd=workspace, mode="repl")
            before = (chat / "session.jsonl").read_bytes()
            other = _hold(chat)
            try:
                await agent.prompt(session, _said("second"))
                # js's own page puts the words back in its box
                await agent.initialize(1, acp.ClientCapabilities.model_validate({"_meta": {"js": True}}))
                with pytest.raises(RequestError):
                    await agent.prompt(session, _said("third"))
            finally:
                _release(other)
            assert (chat / "session.jsonl").read_bytes() == before
            said = [each.content.text for each in client.updates if isinstance(each, acp.AgentMessageChunk)]
            return "".join(said), msgs.CHAT_READ_ONLY.text(pid=other.pid, path=chat)

        said, line = asyncio.run(run())
    assert f"{line}\n\nReply" in said
    assert len(requests) == 2
    assert "Reply 0." in str(requests[1][1]["messages"])


def test_a_client_that_reads_js_meta_steers_with_a_prompt_and_leaves_no_empty_chat(tmp_path, monkeypatch):
    replies = _script(_call("shell", command="sleep 1"), ({"content": "Both read."}, "stop"))
    with model_server(replies) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url, "shell:eager")

        async def refuse():
            raise AssertionError("asked, with everything allowed")

        async def run():
            agent, client = _agent()
            client.on_permission = refuse
            await agent.initialize(1, acp.ClientCapabilities.model_validate({"_meta": {"js": True}}))
            session = (await agent.new_session(str(workspace))).session_id
            await agent.new_session(str(workspace))
            await agent.set_config_option("approval", session, "all")
            first = asyncio.create_task(agent.prompt(session, _said("sleep")))
            while not any(isinstance(each, acp.ToolCallProgress) for each in client.updates):
                await asyncio.sleep(0.01)
            answers = await asyncio.gather(first, agent.prompt(session, _said("and this")))
            agent.drop_empty()
            return session, [each.stop_reason for each in answers]

        session, reasons = asyncio.run(run())
    assert reasons == ["end_turn", "end_turn"]
    assert "and this" in str(requests[1][1]["messages"][-1])
    assert [each.name for each in session_store.project_folder(workspace).iterdir()] == [session]
