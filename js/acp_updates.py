"""What an ACP client is told of a turn: the worker's events as session updates."""

from __future__ import annotations

import asyncio
import json
import math
import os
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import headless
from .acp_library import schema as acp
from .acp_turn import DIFF_MAX_CHARS, LaterError, shown
from .attach import fenced

NOT_RUN = "Not run: the user stopped the turn"
TOOL_KINDS = {
    "read": "read", "write": "edit", "edit": "edit", "shell": "execute",
    "patch": "edit", "remove": "delete",
    "pi_read": "read", "pi_write": "edit", "pi_edit": "edit", "pi_bash": "execute",
    "search": "search", "fs_search": "search", "fetch": "fetch", "browse": "fetch",
    "serper_search": "search", "grok_search": "search", "docs_search": "search",
}
# The words before the argument that tells one call of a tool from another.
_TITLES = {
    "read": ("Read", "file_path"), "pi_read": ("Read", "path"),
    "write": ("Write", "file_path"), "pi_write": ("Write", "path"),
    "patch": ("Edit", "file_path"), "edit": ("Edit", "file_path"), "pi_edit": ("Edit", "path"),
    "remove": ("Delete", "path"), "fs_search": ("Search files for", "pattern"),
    "fetch": ("Fetch", "url"), "browse": ("Open", "url"), "browser_probe": ("Open", "url"),
    "serper_search": ("Search the web for", "query"), "grok_search": ("Search the web for", "question"),
    "docs_search": ("Look up", "topic"), "skill": ("Skill", "name"), "kernel": ("Python:", "code"),
    "terminal_session": ("Terminal:", "command"), "generate": ("Generate", "operation"),
}
TITLE_CHARS = 200
# Among the tools a session allows: all of them.
EVERY_TOOL = "*"
# The kinds whose results are text as it stands, not Markdown.
_FENCED = frozenset({"execute", "read", "search"})


# The fields of a tool call, in the order the protocol's schema has them.
_CALL = ("toolCallId", "title", "name", "kind", "status", "content", "locations", "rawInput", "rawOutput", "_meta")
_CALL_UPDATE = ("toolCallId", "kind", "status", "title", "name", "content", "locations", "rawInput", "rawOutput", "_meta")


def _line(text: str) -> str:
    first, *more = text.strip().split("\n")
    return first[:TITLE_CHARS - 1] + "…" if len(first) > TITLE_CHARS else first + (" …" if more else "")


def _text(text: str) -> dict:
    return {"content": {"text": text, "type": "text"}, "type": "content"}


def update(kind: str, /, **fields: Any) -> dict:
    """The session update ``kind`` as it goes over the wire: a dict, since one
    is sent for every token and the library's types cost four times as much.
    A field that is None is left out."""
    return {**{name: value for name, value in fields.items() if value is not None}, "sessionUpdate": kind}


def _call(order: tuple[str, ...], **fields: Any) -> dict:
    return {name: fields[name] for name in order if fields.get(name) is not None}


def _progress(**fields: Any) -> dict:
    return update("tool_call_update", **_call(_CALL_UPDATE, **fields))


def _finite(value: Any) -> Any:
    """``value`` without the numbers JSON has no word for."""
    if isinstance(value, dict):
        return {key: _finite(each) for key, each in value.items()}
    if isinstance(value, list):
        return [_finite(each) for each in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


@dataclass
class Call:
    """A tool call as the client knows it."""

    row: str
    session_id: str
    fields: dict
    running: bool = False
    # The subagents a `task` call started: how many it starts, and what each
    # is doing, by its handle.
    workers_due: int = 0
    workers: dict[str, dict] = field(default_factory=dict)
    # It returned, while subagents it started still run.
    returned: bool = False
    # What the client's terminal for this command shows; None without one.
    printed: str | None = None

    @property
    def workers_left(self) -> bool:
        return self.workers_due > sum(worker["ended"] for worker in self.workers.values())


class TurnUpdates:
    """One turn's updates. A call is known by the subagent that made it (None
    for the main agent) and its id, which two agents may both use."""

    def __init__(self, connection, session_id: str, cwd: Path, allowed: set[str] | None = None,
                 shows: frozenset[str] = frozenset(), told: set[str] | None = None):
        self.connection = connection
        self.session_id = session_id
        self.cwd = cwd
        # The tools the user allowed for the whole session.
        self.allowed = allowed if allowed is not None else set()
        # What the client can show of `subagents` (as sessions of their own),
        # `compaction`, `notices` and `terminal_output` (a command's output in
        # a terminal of its own, told in `_meta`). `js`: it reads what js adds
        # under `_meta.js`, and takes outputs whole.
        self.shows = shows
        # What the client was told in this session that the chat's file lost.
        self.told = told if told is not None else set()
        self.compacting: set[str] = set()
        self.children: dict[str, str] = {}
        self.calls: dict[tuple[str | None, Any], Call] = {}
        self.stop_reason = "end_turn"
        self.streamed_text = False
        self._next_message()
        # What the chat had used before the turn, and what the turn has.
        self.used_before: dict = {}
        # Whether the turn's worker has the chat and the prompt.
        self.began = False
        self.usage: acp.Usage | None = None
        # Set while the turn is on hold: it asks the client nothing.
        self.quiet = asyncio.Event()
        # Updates kept back from a hold until `resume`, None outside one.
        self.held: list | None = None
        # When what a replay tells happened, in epoch seconds; None while a turn runs.
        self.at: float | None = None
        self.context: dict = {}

    def _next_message(self) -> None:
        """What the model says from here on is a message of its own."""
        self.message_id, self.thought_id = str(uuid4()), str(uuid4())

    # -- sending -----------------------------------------------------------

    async def send(self, update, session_id: str | None = None) -> None:
        if self.at is not None:
            update = self._with_js(update, at=int(self.at * 1000))
        if self.held is not None:
            self.held.append((update, session_id))
            return
        await self.connection.session_update(session_id=session_id or self.session_id, update=update)

    def _with_js(self, update: dict, **told: Any) -> dict:
        """``update`` with ``told`` under `_meta.js`, for a client that asked for it."""
        if "js" not in self.shows:
            return update
        meta = update.get("_meta") or {}
        return {**update, "_meta": {**meta, "js": {**meta.get("js", {}), **told}}}

    def _shown(self, text: str) -> str:
        return shown(text, whole="js" in self.shows)

    async def resume(self) -> None:
        """Send what was kept back, in order, and send from here on. The calls
        still running are named again: a client files them under the prompt
        that is open, and it knows them from the last one."""
        self.quiet.clear()
        self._next_message()
        for call in self.calls.values():
            if call.running:
                await self.connection.session_update(session_id=call.session_id, update=_progress(
                    toolCallId=call.row, status="in_progress", **call.fields))
        await self.send_held()

    async def send_held(self) -> None:
        held, self.held = self.held or [], None
        for update, session_id in held:
            await self.send(update, session_id)

    @property
    def running(self) -> int:
        """How many of the main agent's tool calls are running."""
        return sum(call.running and not call.returned for (worker, _), call in self.calls.items() if worker is None)

    # -- tool calls ----------------------------------------------------------

    def _path(self, name: str, path: Any) -> str | None:
        if not isinstance(path, str) or not path or "\0" in path:
            return None
        target = self.cwd / os.path.expanduser(path)
        with suppress(OSError, RuntimeError):
            target = target.parent.resolve() / target.name if name == "remove" else target.resolve()
        return str(target)

    def _short(self, path: str) -> str:
        with suppress(ValueError):
            return str(Path(path).relative_to(self.cwd))
        return path

    def _title(self, name: str, args: Any, path: str | None) -> str:
        if not isinstance(args, dict):
            return name
        if isinstance(args.get("command"), str) and args["command"].strip() and TOOL_KINDS.get(name) == "execute":
            return _line(args["command"])
        if name == "task" and isinstance(args.get("tasks"), list):
            labels = args.get("labels") if isinstance(args.get("labels"), list) else []
            named = [str(label) for label in labels] or [str(args.get("agent_id") or "").removeprefix("subagents/")]
            return _line("Subagents: " + ", ".join(named))
        words, key = _TITLES.get(name, (name, ""))
        value = args.get(key) or args.get("file_path") or args.get("path")
        if key in ("file_path", "path") and path is not None:
            value = self._short(path)
        if not isinstance(value, str) or not value.strip():
            action = args.get("action")
            return f"{name} {action}" if isinstance(action, str) and action else words if key else name
        return _line(f"{words} {value}") if key else name

    def tool_fields(self, call: dict) -> dict:
        name = call.get("name") or "Tool"
        kind = TOOL_KINDS.get(name, "other")
        arguments = headless._arguments(call.get("arguments"))
        args = arguments if isinstance(arguments, dict) else {}
        if kind == "execute" and not args.get("command"):
            kind = "other"  # a poll of a command, a wait for it, its end
        path = self._path(name, args.get("file_path") or args.get("path"))
        locations = None
        if path is not None and kind in {"read", "edit", "delete", "search"}:
            line = args.get("start_line")
            locations = [{"path": path, "line": line} if type(line) is int and line > 0 else {"path": path}]
        return dict(title=self._title(name, arguments, path), name=name, kind=kind, rawInput=_finite(arguments),
                    locations=locations)

    def _proposed(self, call: dict) -> list | None:
        """The change an edit asks to make, for the client to show before it is made."""
        name = call.get("name")
        args = headless._arguments(call.get("arguments"))
        if TOOL_KINDS.get(str(name)) != "edit" or not isinstance(args, dict):
            return None
        path = self._path(str(name), args.get("file_path") or args.get("path"))
        if path is None:
            return None
        if isinstance(args.get("content"), str):
            before = None
            # The file of a saved call has changed since: what a client of js's is told is what was written.
            with suppress(OSError, UnicodeDecodeError):
                if not (self.at is not None and "js" in self.shows) and os.path.getsize(path) <= DIFF_MAX_CHARS:
                    before = Path(path).read_text(encoding="utf-8")
            after = (before or "") + args["content"] if args.get("append") else args["content"]
            return _diffs([{"path": path, "before": before, "after": after}])
        edits = args.get("edits") if isinstance(args.get("edits"), list) else [args]
        return _diffs([{"path": path, "before": edit.get("old_string"), "after": edit.get("new_string")}
                       for edit in edits if isinstance(edit, dict)])

    async def start_tool(self, call: dict) -> Call:
        worker = call.get("worker")
        session_id = self.children.get(worker, self.session_id)
        fields = self.tool_fields(call)
        if worker is not None and session_id == self.session_id:
            # Told apart from the main agent's own calls.
            fields["title"] = f"[{worker}] {fields['title']}"
        args = fields["rawInput"]
        due = len(args["tasks"]) if (call.get("name") == "task" and isinstance(args, dict)
                                     and isinstance(args.get("tasks"), list)) else 0
        made = self.calls[worker, call.get("id")] = Call(uuid4().hex, session_id, fields, workers_due=due)
        content, meta = self._proposed(call), None
        if fields["kind"] == "execute" and "terminal_output" in self.shows:
            made.printed = ""
            content = [{"terminalId": made.row, "type": "terminal"}]
            meta = {"terminal_info": {"terminal_id": made.row, "cwd": str(self.cwd)}}
        await self.send(update("tool_call", **_call(
            _CALL, toolCallId=made.row, status="pending", content=content, _meta=meta, **fields)), session_id)
        return made

    @staticmethod
    def _print(call: Call, text: str) -> dict:
        """What the client's terminal has to add to show ``text``: the new end
        of it, or all of it on a cleared screen."""
        old, call.printed = call.printed or "", text
        data = text[len(old):] if text.startswith(old) else f"\x1b[H\x1b[2J\x1b[3J{text}"
        return {"terminal_output": {"terminal_id": call.row, "data": data}}

    async def _finish(self, key: tuple[str | None, Any], ok: bool, text: str, *, output: str | None = None,
                      exit_code: int | None = None, diffs: list | None = None) -> None:
        """End the call ``key`` names. ``output`` is what a command printed, without js's words around it."""
        call = self.calls.pop(key)
        content = _diffs(diffs or [])
        if not content and text:
            content = [_text(fenced(self._shown(text).rstrip()) if call.fields["kind"] in _FENCED else self._shown(text))]
        content = (content or []) + self._sessions(call)
        raw = self._shown(text if output is None else output)
        meta = None
        if call.printed is not None:
            content = None  # it is in the terminal
            meta = self._print(call, raw if exit_code is not None else self._shown(text))
            meta["terminal_exit"] = {"terminal_id": call.row, "exit_code": exit_code}
        if exit_code is not None:
            raw = {"output": raw, "exitCode": exit_code}
        await self.send(_progress(
            toolCallId=call.row, status="completed" if ok else "failed", content=content, rawOutput=raw, _meta=meta,
        ), call.session_id)

    async def finish_pending(self, message: str) -> None:
        """End what is still open: the turn is over."""
        for compaction in list(self.compacting):
            with suppress(ConnectionError, OSError):
                await self._compaction({"id": compaction, "stage": "cancelled"})
        for key, call in list(self.calls.items()):
            with suppress(ConnectionError, OSError):
                await self._finish(key, False, self._workers_said(call) or message)

    async def approve(self, call: dict) -> str | None:
        """Ask the client whether ``call`` may run: None, or why not."""
        key = call.get("worker"), call.get("id")
        made = self.calls.get(key) or await self.start_tool(call)
        # An `on tool_call` handler may have rewritten the arguments since.
        fields = self.tool_fields(call)
        if key[0] is not None and made.session_id == self.session_id:
            fields["title"] = made.fields["title"]
        made.fields = fields
        refusal = await self._ask(made, self._proposed(call))
        if refusal is NOT_RUN and key[0] is not None:
            raise LaterError  # a subagent waits for the steer and asks again
        if refusal is not None:
            if key[0] is not None:
                # The main agent's calls end with their result, a subagent's here.
                await self._finish(key, False, refusal)
            return refusal
        made.running = True
        await self.send(_progress(toolCallId=made.row, status="in_progress", **made.fields),
                        made.session_id)
        return None

    async def _ask(self, made: Call, proposed: list | None) -> str | None:
        if self.quiet.is_set():
            return NOT_RUN
        name = made.fields["name"]
        if name in self.allowed or EVERY_TOOL in self.allowed:
            return None
        asked = asyncio.ensure_future(self.connection.request_permission(
            session_id=made.session_id,
            tool_call=_call(_CALL_UPDATE, toolCallId=made.row, status="pending", content=proposed, **made.fields),
            options=[
                {"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "always", "name": f"Allow {name} for this session", "kind": "allow_always"},
                {"optionId": "deny", "name": "Reject", "kind": "reject_once"},
            ],
        ))
        quiet = asyncio.ensure_future(self.quiet.wait())
        try:
            await asyncio.wait({asked, quiet}, return_when=asyncio.FIRST_COMPLETED)
            if self.quiet.is_set():
                return NOT_RUN
            response = asked.result()
        except Exception:  # noqa: BLE001 - an unanswered question is no permission
            return "Tool permission could not be obtained from the ACP client"
        finally:
            asked.cancel()
            quiet.cancel()
        outcome = getattr(response, "outcome", None)
        chosen = outcome.option_id if isinstance(outcome, acp.AllowedOutcome) else None
        if chosen == "always":
            self.allowed.add(name)
        if chosen not in ("allow", "always"):
            return "Tool permission was denied by the ACP client"
        return None

    async def _output(self, event: dict) -> None:
        """What a running command has printed so far."""
        call = self.calls.get((event.get("worker"), event.get("id")))
        if call is None or not call.running:
            return
        text = shown(event["text"])
        terminal = call.printed is not None
        await self.send(_progress(toolCallId=call.row, status="in_progress",
                                  content=None if terminal else [_text(fenced(text.rstrip()))], rawOutput=text,
                                  _meta=self._print(call, text) if terminal else None),
                        call.session_id)

    async def _done(self, event: dict) -> None:
        """A call returned."""
        key = event.get("worker"), event.get("id")
        call = self.calls.get(key)
        if call is None or call.returned:
            return
        ok = bool(event.get("ok"))
        if ok and call.workers_left:
            call.returned = True
            await self._show_workers(call)
            return
        await self._finish(key, ok, event.get("text") or "", output=event.get("output"),
                           exit_code=event.get("exit_code"), diffs=event.get("diffs"))

    # -- subagents -----------------------------------------------------------

    @staticmethod
    def _workers_said(call: Call) -> str:
        return "\n".join(f"{worker['label']}: {worker['state']}" for worker in call.workers.values())

    async def _show_workers(self, call: Call) -> None:
        said = self._workers_said(call)
        if said:
            await self.send(_progress(toolCallId=call.row, status="in_progress",
                                      content=[_text(said), *self._sessions(call)], rawOutput=said),
                            call.session_id)

    def _sessions(self, call: Call) -> list:
        """The sessions of the subagents ``call`` started, for a client that shows them."""
        return [{"sessionId": self.children[handle], "type": "session"}
                for handle in call.workers if handle in self.children]

    async def _subagent(self, event: dict) -> None:
        """A subagent began or ended: its `task` call is open until all of it are done."""
        handle, state = event["handle"], event["state"]
        key = event.get("parent"), event.get("call")
        call = self.calls.get(key)
        if "subagents" in self.shows:
            await self._child(event, call)
        if call is None:
            return
        call.workers[handle] = {"label": event.get("label") or handle, "state": state, "ended": state != "running"}
        if not call.returned or call.workers_left:
            await self._show_workers(call)
        else:
            await self._finish(key, all(worker["state"] == "done" for worker in call.workers.values()),
                               self._workers_said(call))

    async def _child(self, event: dict, call: Call | None) -> None:
        """Tell a client that shows subagents of one: a session of its own under its parent's."""
        handle, state = event["handle"], {"state": "running" if event["state"] == "running" else "idle"}
        parent = self.children.get(event.get("parent"), self.session_id)
        told = {key: event[key] for key in ("state", "model", "cost") if event.get(key)}
        if (child := self.children.get(handle)) is not None:
            await self.send(self._with_js(_subagent_update(child, state=state), **told), parent)
            return
        child = self.children[handle] = f"{self.session_id}.{handle}.{uuid4().hex[:8]}"
        await self.send(_subagent_update(child, title=event.get("label") or handle, description=event.get("agent")),
                        parent)
        tasks = call.fields["rawInput"].get("tasks") if call is not None else None
        with suppress(LookupError, TypeError):
            await self.send(update(
                "session_message", messageId=str(uuid4()), senderSessionId=parent, recipientSessionId=child,
                content=[{"text": str(tasks[event["index"] - 1]), "type": "text"}]), child)
        await self.send(self._with_js(_subagent_update(child, state=state), **told), parent)

    # -- the worker's events ---------------------------------------------------

    async def _says(self, event: dict) -> None:
        """Text or reasoning of the main agent, or of a subagent the client shows."""
        worker, delta, said = event.get("worker"), event.get("delta"), event["type"] == "text"
        if not delta or (worker is not None and worker not in self.children):
            return
        chunk = {"content": {"text": delta, "type": "text"}}
        if worker is None:
            self.streamed_text |= said
            chunk["messageId"] = self.message_id if said else self.thought_id
        chunk["sessionUpdate"] = "agent_message_chunk" if said else "agent_thought_chunk"
        await self.send(chunk, self.children.get(worker))

    async def _context(self, event: dict, session_id: str | None = None) -> None:
        """How full the chat's context is, and what the chat has cost."""
        used, size, cost = event.get("used"), event.get("size"), event.get("cost")
        if used and size:
            await self.send(update(
                "usage_update", used=used, size=size, cost={"amount": float(cost), "currency": "USD"} if cost else None),
                session_id)

    def _count(self, usage: dict) -> None:
        turn = {name: max(0, int(usage.get(name) or 0) - int(self.used_before.get(name) or 0)) for name in (
            "input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens", "cache_write_tokens")}
        if not (turn["input_tokens"] and turn["output_tokens"]):
            return  # nobody said, and ACP has no word for that but leaving it out
        self.usage = acp.Usage(
            total_tokens=turn["input_tokens"] + turn["output_tokens"], input_tokens=turn["input_tokens"],
            output_tokens=turn["output_tokens"], thought_tokens=turn["reasoning_tokens"],
            cached_read_tokens=turn["cache_read_tokens"], cached_write_tokens=turn["cache_write_tokens"])

    async def emit(self, event: dict) -> None:
        kind = event["type"]
        if kind in {"text", "reasoning"}:
            await self._says(event)
        elif kind == "tool_call" and (None, event.get("id")) not in self.calls:
            await self.start_tool(event)
        elif kind == "call_output":
            await self._output(event)
        elif kind == "call_done":
            await self._done(event)
        elif kind == "tool_result":
            # One that never ran: `call_done` told of the others.
            result = event.get("result")
            text = result if isinstance(result, str) else event.get("summary") or json.dumps(result, default=str)
            await self._done({"id": event.get("id"), "ok": event.get("ok", True), "text": text})
        elif kind == "subagent":
            await self._subagent(event)
        elif kind == "reply" and event.get("worker") is not None:
            if event["worker"] in self.children:
                await self._context(event, self.children[event["worker"]])
        elif kind == "reply":
            self._next_message()
            self.context = event
            await self._context(event)
        elif kind == "title":
            await self.send(update("session_info_update", title=event.get("title")))
        elif kind == "compaction" and "compaction" in self.shows:
            await self._compaction(event)
        elif kind == "retry" and "notices" in self.shows:
            await self.send(update(
                "notice", severity="warning",
                title=f"Retry {event.get('attempt')} of {event.get('attempts')} in {event.get('delay') or 0:.0f} s",
                description=event.get("message") or None))
        elif kind == "loss" and event["text"] not in self.told:
            self.told.add(event["text"])
            if "notices" in self.shows:
                await self.send(update("notice", severity="warning", title=event["text"]))
            else:
                await self.send(update("agent_message_chunk", content={"text": event["text"], "type": "text"},
                                       messageId=str(uuid4())))
        elif kind == "notice" and "notices" in self.shows:
            await self.send(update("notice", severity="warning", title=event["text"]))
        elif kind == "held":
            self.held = []
        elif kind == "start":
            self.began = bool(event.get("file"))  # a run that opened no chat says `start` too
            self.used_before = self.used_before or event.get("usage") or {}
        elif kind == "end":
            await self._end(event)

    async def _compaction(self, event: dict) -> None:
        """A compaction began or ended. One the user asked for and js skipped
        ends with the reason: silence would read as done."""
        done, stage = event["id"], event["stage"]
        if stage == "start":
            self.compacting.add(done)
        else:
            self.compacting.discard(done)
        status = {"start": "in_progress", "success": "completed", "cancelled": "cancelled"}.get(stage, "failed")
        await self.send(update(
            "compaction_update", compactionId=done, status=status,
            error=event.get("detail") if status == "failed" else None))

    async def _end(self, event: dict) -> None:
        if event.get("ok") and not self.streamed_text and (answer := event.get("answer")):
            await self.send(update("agent_message_chunk", content={"text": answer, "type": "text"},
                                   messageId=self.message_id))
        if isinstance(event.get("usage"), dict):
            self._count(event["usage"])
            if "js" in self.shows:
                # The last reply was told before it was charged.
                await self._context({**self.context, "cost": event["usage"].get("cost")})
        reason = event.get("stop_reason")
        if reason in {"end_turn", "max_tokens", "refusal", "cancelled"}:
            self.stop_reason = reason


def _subagent_update(child: str, **fields: Any) -> dict:
    return update("subagent_update", sessionId=child, **fields)


def _diffs(changes: list[dict]) -> list | None:
    return [{"path": change["path"], **({"oldText": change["before"]} if isinstance(change.get("before"), str) else {}),
             "newText": change["after"], "type": "diff"}
            for change in changes
            if isinstance(change.get("after"), str)
            and len(change.get("before") or "") + len(change["after"]) <= DIFF_MAX_CHARS] or None
