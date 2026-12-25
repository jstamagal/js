"""`/tools` changes the model's tools for the rest of a chat: `session
ENTRY...` takes the tool policy's entries (NAME, NAME:lazy, NAME:ban, globs,
tag:NAME), applied in order over the chat's tools now with a later entry
winning, from any tool js has; `reset` returns to the agent's own set, `show`
prints what the model is sent for a tool and `edit` edits a tool's
description in the home's copy. A change reaches the next model call, is
journaled in the session file so a resumed chat keeps it, and is told to the
model once at its next user message."""

from __future__ import annotations

import asyncio
import json
import re
import stat

import pytest
from tool_loading import defined_tools
from turn_driver import config, one_turn, reply

from js import (
    memory,
    messages as msgs,
    paths,
    persona,
    repl,
    repl_agent_commands,
    repl_commands,
    repl_state,
    runtime,
    snippets,
)
from js.toolkit import ToolContext, policy as tool_policy, web_search
from js.toolkit.descriptions import render_tool_name_sections
from js.toolkit.registry import build_default_registry, reload_descriptions
from js.turn_surface import SurfaceJournal

AGENT_TOOLS = ("shell:eager", "read:eager", "fs_search:eager", "fetch:lazy")


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A REPL state on an agent with shell, read and fs_search, fetch lazy;
    `chat.run(line)` runs a command and returns what it said, by entry."""
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "cwd", tmp_path)
    cfg = config(tmp_path)
    cfg.session_file.parent.mkdir(parents=True, exist_ok=True)
    said: list[tuple[msgs.Message, dict]] = []
    real_say = msgs.say

    def say(message, /, **fields):
        said.append((message, fields))
        real_say(message, **fields)

    monkeypatch.setattr(msgs, "say", say)

    class Chat:
        def __init__(self):
            self.cfg = cfg
            self.state = self.fresh_state()

        def fresh_state(self):
            spec = persona.PromptSpec(system="", tool_selectors=AGENT_TOOLS)
            return repl.live_state(cfg, spec, messages=[],
                                   tool_registry=build_default_registry().select(AGENT_TOOLS))

        def run(self, line):
            said.clear()
            handled = repl_commands.handle_command(line, self.state, cfg)
            assert handled
            repl_commands.finished_here(handled)
            return list(said)

        def sent_tools(self, *replies):
            """The tools each model call of one turn is sent, by name; the
            tools each call's messages define are in `defined`."""
            seen, script = [], [*replies, reply(text="ok")]
            self.defined = []

            def stream(**kwargs):
                seen.append([tool.name for tool in kwargs["tools"] or ()])
                self.defined.append(defined_tools(kwargs["messages"]))
                return script.pop(0)

            monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
            one_turn(cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
                     tool_registry=self.state.tool_registry, tool_context=ToolContext(cwd=tmp_path))
            return seen

        def run_line_tools(self):
            """The tools= count on the turn's run line, and the tools its
            first model call is sent."""
            sink, seen = _Sink(), []

            def stream(**kwargs):
                seen.append([tool.name for tool in kwargs["tools"] or ()])
                return reply(text="ok")

            monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
            one_turn(cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None, sink=sink),
                     tool_registry=self.state.tool_registry, tool_context=ToolContext(cwd=tmp_path),
                     trace=True)
            [fields] = [dict(event.fields)["fields"] for event in sink.events if event.name == "run_line"]
            [count] = [int(bit.partition("=")[2]) for bit in fields if bit.startswith("tools=")]
            return count, seen[0]

    yield Chat()
    reload_descriptions()


class _Sink:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


def note_parts(note):
    """The tools note by part: the names it gives as the tools "now", and as
    "removed" and "added" where it has those, read through js's own snippets."""
    parts = {}
    for part in ("removed", "added"):
        if found := re.search(r"\s*" + _snippet_pattern(f"tools-{part}"), note):
            parts[part] = set(found[1].split(", "))
            note = note.replace(found[0], "")
    if note == snippets.render("tools-none", CHANGES=""):
        return {"now": set(), **parts}
    now = re.fullmatch(_snippet_pattern("tools-now", CHANGES=""), note)
    assert now, note
    return {"now": set(now[1].split(", ")), **parts}


def _snippet_pattern(name, **fields):
    """A regex for the snippet's text, whose group is the tool names in it."""
    return re.escape(snippets.render(name, TOOLS="TOOL-NAMES", **fields)).replace(re.escape("TOOL-NAMES"), r"([\w, ]+)")


def names_of(said, entry):
    return {name for message, fields in said if message is entry for name in fields["names"].split(", ")}


def test_star_ban_leaves_no_tools_and_tells_the_model(chat):
    said = chat.run("/tools session *:ban")

    assert names_of(said, msgs.TOOLS_REMOVED) == {"shell", "read", "fs_search", "tool_discovery"}
    # fetch was the agent's lazy tool: it leaves the catalog.
    assert names_of(said, msgs.TOOLS_NOT_LOADABLE) == {"fetch"}
    assert names_of(said, msgs.TOOLS_ADDED) == set()
    assert chat.sent_tools() == [[]]
    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": set(), "removed": {"shell", "read", "fs_search", "tool_discovery"}}


def test_a_bare_name_adds_a_tool_the_agent_does_not_have(chat, monkeypatch):
    # Only grok_search asks the logins for their models.
    monkeypatch.setattr(web_search, "grok_lookup", None)
    said = chat.run("/tools session generate")

    assert names_of(said, msgs.TOOLS_ADDED) == {"generate"}
    assert names_of(said, msgs.TOOLS_REMOVED) == set()
    sent = chat.sent_tools()[0]
    assert "generate" in sent and {"shell", "read", "fs_search"} <= set(sent)
    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": set(sent), "added": {"generate"}}


def test_nothing_waits_for_the_logins_on_the_loop(chat, monkeypatch):
    asked = []

    def unavailable(name, _context):
        # to_thread's workers run no loop; the screen's thread does.
        if name == "grok_search":
            asked.append(asyncio._get_running_loop() is not None)

    monkeypatch.setattr(web_search, "unavailable", unavailable)
    for line in ("/tools session GROK_*", "/tools", "/tools show grok*"):
        chat.run(line)
    assert "grok_search" in chat.sent_tools()[0]
    assert asked and not any(asked)


def test_globs_add_and_remove_what_they_match(chat):
    said = chat.run("/tools session fs_*:ban re?d:ban, browser_*")

    assert names_of(said, msgs.TOOLS_REMOVED) == {"fs_search", "read"}
    assert names_of(said, msgs.TOOLS_ADDED) == {"browser_probe"}
    assert set(chat.sent_tools()[0]) == {"shell", "browser_probe", "tool_discovery"}


def test_star_adds_every_tool_and_names_each(chat):
    said = chat.run("/tools session *")

    added = names_of(said, msgs.TOOLS_ADDED)
    assert {"generate", "write", "fetch"} <= added
    assert set(chat.sent_tools()[0]) == {"shell", "read", "fs_search", "tool_discovery"} | added


def test_a_tool_that_cannot_run_at_send_time_is_never_claimed(chat, monkeypatch):
    # An earlier turn left a search key on the shared context; this turn's
    # settings have none, so the turn will not send serper_search.
    monkeypatch.setattr(runtime.T.STOCK_CONTEXT, "serper_api_key", "stale-key")

    said = chat.run("/tools session serper_search")

    assert names_of(said, msgs.TOOLS_ADDED) == set()
    assert [fields for message, fields in said if message is msgs.TOOLS_CANNOT_RUN] == [{"name": "serper_search"}]
    assert chat.state.pending_notes == []
    assert "serper_search" not in chat.sent_tools()[0]

    said = chat.run("/tools session *")

    assert "serper_search" not in names_of(said, msgs.TOOLS_ADDED)
    [note] = chat.state.pending_notes
    assert "serper_search" not in note_parts(note)["now"]
    # The chat's tool list was sent before the change and stays; the tools
    # the change added are defined in the turn's messages.
    sent = chat.sent_tools()[0]
    assert "serper_search" not in sent and "serper_search" not in chat.defined[0]
    assert set(sent) | chat.defined[0] == note_parts(note)["now"]
    assert chat.run_line_tools()[0] == len(sent)


def test_an_unknown_name_is_named_and_changes_nothing(chat):
    said = chat.run("/tools session no_such_tool, read:ban")

    assert [fields for message, fields in said if message is msgs.TOOLS_UNKNOWN] == [{"name": "no_such_tool"}]
    assert names_of(said, msgs.TOOLS_REMOVED) == {"read"}
    assert names_of(said, msgs.TOOLS_ADDED) == set()


def test_a_token_that_changes_nothing_says_nothing_of_it(chat):
    said = chat.run("/tools session shell")

    assert names_of(said, msgs.TOOLS_ADDED) == names_of(said, msgs.TOOLS_REMOVED) == set()
    assert chat.state.pending_notes == []


def test_reset_returns_to_the_agents_own_tools(chat):
    before = chat.sent_tools()
    chat.run("/tools session *:ban, generate")

    said = chat.run("/tools reset")

    assert names_of(said, msgs.TOOLS_REMOVED) == {"generate"}
    assert names_of(said, msgs.TOOLS_ADDED) == {"shell", "read", "fs_search", "tool_discovery"}
    assert names_of(said, msgs.TOOLS_LAZY) == {"fetch"}
    assert chat.sent_tools() == before
    assert "operator" not in memory.load_tool_surface(chat.cfg.session_file)
    # The model saw no turn on the changed tools: they are back to what it
    # last saw, so it gets no note.
    assert chat.state.pending_notes == []


def test_a_change_undone_before_the_next_turn_queues_no_note(chat):
    chat.state.pending_notes.append("<js-reminder>other</js-reminder>")
    chat.run("/tools session read:ban")
    chat.run("/tools session read")

    assert chat.state.pending_notes == ["<js-reminder>other</js-reminder>"]

    chat.run("/tools session read:ban")
    [_other, note] = chat.state.pending_notes
    assert note_parts(note) == {"now": {"shell", "fs_search", "tool_discovery"}, "removed": {"read"}}


def test_the_note_names_what_was_removed_and_added(chat):
    chat.run("/tools session *:ban shell generate")

    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": {"shell", "generate"},
                                "removed": {"read", "fs_search", "tool_discovery"}, "added": {"generate"}}


def test_the_note_counts_changes_from_what_the_model_last_saw(chat):
    chat.run("/tools session read:ban")
    chat.run("/tools session generate")

    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": {"shell", "fs_search", "tool_discovery", "generate"},
                                "removed": {"read"}, "added": {"generate"}}
    repl._take_pending_notes(chat.cfg, chat.state, {"role": "user", "content": "hi"})
    chat.sent_tools()

    chat.run("/tools session generate:ban")

    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": {"shell", "fs_search", "tool_discovery"}, "removed": {"generate"}}


def test_the_run_line_counts_the_tools_the_turn_sends(chat):
    chat.run("/tools session *:ban, shell")
    assert chat.run_line_tools() == (1, ["shell"])

    # Without tool_discovery the chat has no other way to reach a tool, so
    # a change of tools sends the list again.
    chat.run("/tools reset")
    count, sent = chat.run_line_tools()
    assert count == len(sent) == 4

    # With it, the list the chat sent stays.
    chat.run("/tools session *:ban, shell")
    assert chat.run_line_tools() == (4, sent)


def test_a_resumed_chat_has_the_changed_tools(chat):
    chat.run("/tools session shell:ban generate")
    chat.state = chat.fresh_state()

    assert set(chat.sent_tools()[0]) == {"read", "fs_search", "generate", "tool_discovery"}


def test_the_model_loading_a_tool_keeps_the_change(chat):
    chat.run("/tools session shell:ban")

    calls = chat.sent_tools(reply(("c1", "tool_discovery", json.dumps({"load": "native:fetch"}))))
    assert calls[1] == calls[0] and "shell" not in calls[1]
    assert chat.defined == [set(), {"fetch"}]

    chat.state = chat.fresh_state()
    assert set(chat.sent_tools()[0]) == {"read", "fs_search", "tool_discovery"}
    assert chat.defined == [{"fetch"}]


def test_a_banned_lazy_tool_cannot_be_loaded(chat):
    said = chat.run("/tools session fetch:ban")

    assert names_of(said, msgs.TOOLS_NOT_LOADABLE) == {"fetch"}
    assert names_of(said, msgs.TOOLS_REMOVED) == set()

    calls = chat.sent_tools(reply(("c1", "tool_discovery", json.dumps({"load": "native:fetch"}))))
    assert "fetch" not in calls[1]


def test_a_later_entry_wins_over_an_earlier_one(chat):
    chat.run("/tools session *:ban, shell")
    assert chat.sent_tools()[0] == ["shell"]

    chat.run("/tools reset")
    chat.run("/tools session shell, *:ban")
    assert chat.sent_tools() == [[]]


def test_entries_apply_over_the_chats_tools_now(chat):
    chat.run("/tools session *:ban, shell")
    said = chat.run("/tools session generate")

    assert names_of(said, msgs.TOOLS_ADDED) == {"generate"}
    assert set(chat.sent_tools()[0]) == {"shell", "generate"}


def test_lazy_takes_a_tool_off_the_surface_into_the_catalog(chat):
    said = chat.run("/tools session shell:lazy")

    assert names_of(said, msgs.TOOLS_REMOVED) == set()
    assert names_of(said, msgs.TOOLS_LAZY) == {"shell"}
    [note] = chat.state.pending_notes
    assert note_parts(note) == {"now": {"read", "fs_search", "tool_discovery"}, "removed": {"shell"}}

    calls = chat.sent_tools(reply(("c1", "tool_discovery", json.dumps({"load": "native:shell"}))))
    assert "shell" not in calls[0] and calls[1] == calls[0]
    assert chat.defined == [set(), {"shell"}]
    # The load is journaled; a resumed chat has shell loaded, still lazy.
    chat.state = chat.fresh_state()
    assert "shell" not in chat.sent_tools()[0] and chat.defined == [{"shell"}]

    said = chat.run("/tools session shell:lazy")
    assert names_of(said, msgs.TOOLS_LAZY) == {"shell"}
    assert "shell" not in chat.sent_tools()[0] and chat.defined == [set()]


def test_lazy_offers_a_tool_the_agent_does_not_have(chat):
    said = chat.run("/tools session *:ban generate:lazy")

    assert names_of(said, msgs.TOOLS_LAZY) == {"generate"}
    calls = chat.sent_tools(reply(("c1", "tool_discovery", json.dumps({"load": "native:generate"}))))
    assert calls == [["tool_discovery"], ["tool_discovery"]]
    assert chat.defined == [set(), {"generate"}]


def test_eager_brings_a_lazy_tool_onto_the_surface_and_reset_undoes_lazy(chat):
    said = chat.run("/tools session fetch")
    assert names_of(said, msgs.TOOLS_ADDED) == {"fetch"}
    assert "fetch" in chat.sent_tools()[0]

    chat.run("/tools reset")
    chat.run("/tools session read:lazy")
    said = chat.run("/tools reset")
    assert names_of(said, msgs.TOOLS_ADDED) == {"read"}
    assert "read" in chat.sent_tools()[0]


def test_tool_discovery_cannot_be_lazy(chat):
    said = chat.run("/tools session tool_discovery:lazy")

    assert msgs.TOOLS_DISCOVERY_NOT_LAZY in [message for message, _ in said]
    assert names_of(said, msgs.TOOLS_LAZY) == set()
    assert chat.state.pending_notes == []
    said = chat.run("/tools session *:lazy")
    assert "tool_discovery" in chat.sent_tools()[0]
    assert names_of(said, msgs.TOOLS_LAZY) >= {"shell", "read", "fs_search", "generate"}


def test_a_tag_entry_applies_the_tags_entries(chat, tmp_path, monkeypatch):
    config = tmp_path / "tools.yaml"
    config.write_text("tags:\n  web: [fetch, browser_*:lazy]\n")
    monkeypatch.setattr(tool_policy, "tools_config_path", lambda: config)

    said = chat.run("/tools session *:ban, tag:web")

    assert names_of(said, msgs.TOOLS_ADDED) == {"fetch"}
    assert names_of(said, msgs.TOOLS_LAZY) == {"browser_probe"}
    assert set(chat.sent_tools()[0]) == {"fetch", "tool_discovery"}


def test_an_intrinsic_tag_matches_the_tools_that_carry_it(chat):
    said = chat.run("/tools session tag:read_only:ban")

    read_only = {tool.name for tool in build_default_registry().tools if tool.read_only}
    assert {"read", "fs_search"} <= names_of(said, msgs.TOOLS_REMOVED) <= read_only | {"tool_discovery"}
    assert "shell" in chat.sent_tools()[0]


@pytest.mark.parametrize("line", ["shell:weird", "tag:nope", "tag:web:lazy", "read +shell"])
def test_an_entry_the_grammar_refuses_changes_nothing(chat, line):
    said = chat.run(f"/tools session read:ban, {line}")

    assert not any(message in (msgs.TOOLS_REMOVED, msgs.TOOLS_ADDED) for message, _ in said)
    assert set(chat.sent_tools()[0]) == {"shell", "read", "fs_search", "tool_discovery"}
    assert chat.state.pending_notes == []


def test_bare_tools_lists_only_what_the_model_has(chat, capsys):
    chat.run("/tools session read:ban")
    capsys.readouterr()
    said = chat.run("/tools")

    assert names_of(said, msgs.TOOLS_NOW) == {"shell", "fs_search", "tool_discovery"}


@pytest.mark.parametrize("name", ["shell", "generate"])
def test_show_prints_what_the_model_is_sent(chat, capsys, name):
    chat.run(f"/tools show {name}")

    out = capsys.readouterr().out
    tool = build_default_registry().resolve(name)
    present = {"shell", "read", "fs_search", "tool_discovery", name}
    parameters = json.dumps(tool.openai_spec()["function"]["parameters"], ensure_ascii=False)
    assert "".join(parameters.split()) in "".join(out.split())  # however the JSON is laid out
    assert render_tool_name_sections(tool.description, present, tool=name) in out
    assert chat.state.pending_notes == []


def test_edit_changes_the_description_the_model_gets(chat, tmp_path, monkeypatch):
    stock = paths.stock_etc_dir() / "tool_descriptions" / "shell.md"
    stock_text = stock.read_text()
    editor = tmp_path / "editor"
    editor.write_text('#!/bin/sh\nsed -i "1i EDITED-BY-TEST" "$1"\n')
    editor.chmod(editor.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("VISUAL", str(editor))
    descriptions = []

    chat.run("/tools edit shell")

    def stream(**kwargs):
        descriptions.append({t.name: t.spec.description for t in kwargs["tools"]})
        return reply(text="ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    one_turn(chat.cfg, "system", [{"role": "user", "content": "hi"}], runtime.Telemetry(None),
             tool_registry=chat.state.tool_registry, tool_context=ToolContext(cwd=tmp_path))
    assert "EDITED-BY-TEST" in descriptions[0]["shell"]
    assert "EDITED-BY-TEST" not in descriptions[0]["read"]
    assert (paths.etc_dir() / "tool_descriptions" / "shell.md").read_text() == "EDITED-BY-TEST\n" + stock_text
    assert stock.read_text() == stock_text


def test_an_edit_that_breaks_the_description_is_set_aside_and_the_old_one_kept(chat, tmp_path, monkeypatch):
    editor = tmp_path / "editor"
    editor.write_text('#!/bin/sh\nsed -i "/^### timeout/,\\$d" "$1"\n')
    editor.chmod(editor.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("VISUAL", str(editor))
    stock_text = (paths.stock_etc_dir() / "tool_descriptions" / "shell.md").read_text()

    said = chat.run("/tools edit shell")

    target = paths.etc_dir() / "tool_descriptions" / "shell.md"
    [(message, fields)] = [(m, f) for m, f in said if m == msgs.TOOLS_DESCRIPTION_REJECTED]
    assert "timeout" in str(fields["error"])
    assert target.read_text() == stock_text
    rejected = target.with_name("shell.md.rejected")
    assert fields["path"] == rejected and "### timeout" not in rejected.read_text()
    # The next registry js builds still has the tool and its parameter's description.
    reload_descriptions()
    assert build_default_registry().resolve("shell").openai_spec()["function"]["parameters"]["properties"]["timeout"]


def test_a_rebuild_that_fails_on_a_description_keeps_the_surface(chat, monkeypatch):
    before = chat.state.tool_registry

    def broken(*args, **kwargs):
        raise ValueError("missing parameter description 'timeout' in shell.md")

    monkeypatch.setattr(repl_state.run_assembly, "registry_for", broken)
    said = []
    monkeypatch.setattr(repl_state.msgs, "say", lambda message, **fields: said.append((message, fields)))
    assert repl_state.sync_tool_registry_from_live_settings(chat.cfg, chat.state) is not None
    assert chat.state.tool_registry is before
    assert [message for message, _ in said] == [msgs.TOOL_SURFACE_KEPT]


def test_a_tools_change_follows_the_chat_to_another_directory(chat, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sub").mkdir()
    chat.run("/tools session read:ban")
    chat.run("/cd sub")
    assert runtime.T.STOCK_CONTEXT.cwd == (tmp_path / "sub").resolve()

    said = chat.run("/tools")

    assert names_of(said, msgs.TOOLS_NOW) == {"shell", "fs_search", "tool_discovery"}


def test_an_mcp_tool_added_for_the_session_comes_back_on_resume(mcp_chat):
    import asyncio

    from test_tool_list_mcp import host

    mcp_chat.run("/tools session ptyd__term_start")
    assert "ptyd__term_start" in surface_of(mcp_chat).by_name

    # Resumed: a new process, whose host has connected no server yet.
    fresh = host()
    resumed = build_default_registry().select(AGENT_TOOLS, warn=False).lazy_surface(
        runtime.T.STOCK_CONTEXT.cwd, mcp_host=fresh)
    journal = SurfaceJournal(mcp_chat.cfg.session_file, {}, agent_id=mcp_chat.cfg.agent_id, registry=resumed)
    asyncio.run(journal.restore())
    assert "ptyd__term_start" in {tool.name for tool in resumed.tools}
    asyncio.run(fresh.close())


def test_tools_session_names_a_tool_as_the_agent_policy_does(tmp_path):
    """One grammar, one matcher: an entry names a tool by its name, its
    aliases or the name the model sees it by."""
    from dataclasses import replace

    from js.toolkit.registry import _registry_from_tools

    stock = build_default_registry()
    aliased = replace(stock.by_name["fs_search"], aliases=("grep",))
    full = _registry_from_tools(tuple(aliased if tool.name == "fs_search" else tool for tool in stock.tools))
    surface = full.select(AGENT_TOOLS, warn=False).lazy_surface(tmp_path)
    known = repl_agent_commands._known(surface, full)

    for text in ("grep:ban", "GREP", "gre*:lazy"):
        [rule] = tool_policy.expand(tool_policy.parse_text(text, "test"), tool_policy.load_tools_config(), "test")
        assert rule.matches(aliased)
        assert repl_agent_commands._entry_names(rule, known, surface, full) == ["fs_search"]


def test_an_unknown_verb_is_refused(chat):
    said = chat.run("/tools +shell")

    assert [message for message, _ in said] == [msgs.TOOLS_UNKNOWN_VERB]
    assert chat.state.pending_notes == []


# --- the MCP tools: the operator reaches any tool the session's host knows ---


@pytest.fixture
def mcp_chat(chat):
    """`chat`, whose agent's list says nothing of MCP, on a session host
    that has connected server ptyd (term_start, term_stop) and cua."""
    import asyncio

    from test_tool_list_mcp import host

    session_host = host()
    asyncio.run(session_host.discover())
    chat.state.mcp_host = session_host
    return chat


def surface_of(chat):
    return repl_agent_commands._next_surface(chat.state, chat.cfg)[0]


def test_tools_lists_an_eager_server_s_tools_and_its_load(chat, monkeypatch):
    """A session host whose ptyd is eager, connected as the REPL starts."""
    import asyncio
    import copy

    from test_mcp_load_modes import host

    # The start installs the turn's settings on the stock context: a copy here.
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", copy.copy(runtime.T.STOCK_CONTEXT))
    chat.state.mcp_host = host(ptyd="eager")
    asyncio.run(repl_agent_commands.connect_eager_mcp(chat.state, chat.cfg))

    said = chat.run("/tools")
    assert {"ptyd__term_start", "ptyd__term_stop"} <= names_of(said, msgs.TOOLS_NOW)
    [servers] = [fields["servers"] for message, fields in said if message is msgs.TOOLS_MCP_SERVERS]
    assert set(servers.split(", ")) == {msgs.TOOLS_MCP_SERVER.text(name="ptyd", load="eager"),
                                        msgs.TOOLS_MCP_SERVER.text(name="cua", load="lazy")}

    # Made lazy by the operator, its tools are loadable, not gone.
    said = chat.run("/tools session ptyd:lazy")
    assert names_of(said, msgs.TOOLS_LAZY) == {"ptyd__term_start", "ptyd__term_stop"}
    assert not [message for message, _fields in said if message is msgs.TOOLS_REMOVED]
    said = chat.run("/tools")
    assert not {"ptyd__term_start", "ptyd__term_stop"} & names_of(said, msgs.TOOLS_NOW)
    [servers] = [fields["servers"] for message, fields in said if message is msgs.TOOLS_MCP_SERVERS]
    assert set(servers.split(", ")) == {msgs.TOOLS_MCP_SERVER.text(name="ptyd", load="lazy"),
                                        msgs.TOOLS_MCP_SERVER.text(name="cua", load="lazy")}


def test_the_agents_list_leaves_mcp_to_the_model_until_the_operator_bans_it(mcp_chat):
    surface = surface_of(mcp_chat)
    assert surface.mcp_host is not None
    assert "mcp:ptyd__term_start" in json.loads(surface.discover(load="mcp:ptyd__term_start"))["id"]
    assert "mcp:cua__term_stop" in json.loads(surface.discover(load="mcp:cua__term_stop"))["id"]

    mcp_chat.run("/tools session mcp:ban")

    surface = surface_of(mcp_chat)
    assert [item.id for item in surface.catalog() if item.kind == "mcp"] == []
    assert surface.discover(load="mcp:ptyd__term_start").startswith("ERROR")
    assert surface.discover(load="mcp:cua__term_stop").startswith("ERROR")

    mcp_chat.run("/tools session ptyd__term_start:lazy")

    surface = surface_of(mcp_chat)
    assert "mcp:ptyd__term_start" in json.loads(surface.discover(load="mcp:ptyd__term_start"))["id"]
    assert surface.discover(load="mcp:ptyd__term_stop").startswith("ERROR")
    assert surface.discover(load="mcp:cua__term_start").startswith("ERROR")


def test_a_server_name_or_mcp_names_the_tools_the_host_knows(mcp_chat):
    mcp_chat.run("/tools session ptyd")
    assert {"ptyd__term_start", "ptyd__term_stop"} <= set(surface_of(mcp_chat).by_name)
    assert not {name for name in surface_of(mcp_chat).by_name if name.startswith("cua__")}

    mcp_chat.run("/tools session mcp:ban ptyd__term_stop")
    names = set(surface_of(mcp_chat).by_name)
    assert "ptyd__term_stop" in names and "ptyd__term_start" not in names
