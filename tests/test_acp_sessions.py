"""The saved chats an ACP client lists, opens, closes and deletes."""

import asyncio

from acp import schema as acp
from test_acp_stdio import model_server
from test_acp_turn import _call, _Client, _said, _script, _workspace

from js import acp_agent, session_store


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
