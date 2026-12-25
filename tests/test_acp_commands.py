"""What an ACP client can offer the user of js: commands, skills and options."""

import asyncio

from acp import schema as acp
from test_acp_stdio import model_server
from test_acp_turn import _Client, _said, _workspace

from js import acp_agent


def _chat(workspace, *steps):
    """A session with ``steps``: a prompt, or an option and its value. The
    commands it was offered and the text each prompt was answered with."""
    async def run():
        agent = acp_agent.Agent([])
        agent.on_connect(client := _Client())
        session = (await agent.new_session(str(workspace))).session_id
        async with asyncio.timeout(60):
            while not client.updates:
                await asyncio.sleep(0.05)
            offered = [command.name for command in client.updates[0].available_commands]
            answers = []
            for step in steps:
                if isinstance(step, tuple):
                    await agent.set_config_option(step[0], session, step[1])
                    continue
                before = len(client.updates)
                await agent.prompt(session, step if isinstance(step, list) else _said(step))
                answers.append("".join(each.content.text for each in client.updates[before:]
                                       if isinstance(each, acp.AgentMessageChunk)))
        return offered, answers, client.updates
    return asyncio.run(run())


def test_an_offered_command_does_its_job_and_the_model_is_not_asked(tmp_path, monkeypatch):
    with model_server(lambda body, _number: ({"content": "Model."}, "stop")) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        # What a client puts beside a command is no argument of it.
        offered, answers, updates = _chat(workspace, "hello", [*_said("/name My chat"), *_said("client notes")],
                                          "/stats", "/compact", "/set FOO bar", "/rewind", "again")
    assert {"name", "stats", "compact", "rewind"} <= set(offered)
    first, second = ([message["content"] for message in body["messages"] if message["role"] == "user"]
                     for _path, body in requests)
    assert len(first) == len(second) == 1 and second[0].startswith("again")
    assert [each.title for each in updates if isinstance(each, acp.SessionInfoUpdate)] == ["My chat"]
    assert all(answers)


def test_a_skill_and_a_command_file_the_user_picks_reach_the_model(tmp_path, monkeypatch):
    with model_server(lambda body, _number: ({"content": "Model."}, "stop")) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        skill = tmp_path / "profile" / "lib" / "skills" / "haiku"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: haiku\ndescription: Write a haiku.\n---\nTHREE LINES\n")
        command = tmp_path / "profile" / "etc" / "commands" / "review.md"
        command.parent.mkdir(parents=True)
        command.write_text("LOOK AT $ARGUMENTS\n")
        # A file beside the prompt is not what the user typed.
        script = acp.EmbeddedResourceContentBlock(type="resource", resource=acp.TextResourceContents(
            uri="file:///run.sh", text="echo $haiku"))
        offered, _answers, _updates = _chat(workspace, "<wrapped>please $haiku</wrapped> about $5", "/review the diff",
                                            [*_said("what does it do?"), script])
    assert {"$haiku", "review"} <= set(offered)
    first, second, third = [str(body["messages"][-1]["content"]) for _, body in requests]
    assert "THREE LINES" in first and "please $haiku</wrapped> about $5" in first
    assert "LOOK AT the diff" in second
    assert "echo $haiku" in third and "THREE LINES" not in third


def test_an_effort_the_client_chose_is_the_one_the_model_is_asked_for(tmp_path, monkeypatch):
    with model_server(lambda body, _number: ({"content": "Model."}, "stop")) as (base_url, requests):
        workspace = _workspace(tmp_path, monkeypatch, base_url)
        _chat(workspace, ("effort", "low"), "hello", ("effort", "high"), "hello")
    assert [body.get("reasoning_effort") for _, body in requests] == ["low", "high"]
