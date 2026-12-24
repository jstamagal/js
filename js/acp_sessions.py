"""The saved chats an ACP client can list, open and take off its list."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from acp import RequestError, schema as acp

from . import (
    chat_title,
    headless,
    history_record,
    memory,
    paths,
    session_binary,
    session_catalog,
    session_index,
    session_store,
    skills,
)
from .acp_updates import TurnUpdates
from .toolkit.discovery import DISCOVERY_TOOL_NAME

# The name `session/new` gives a chat.
ACP_NAME = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
# In a chat's directory: a client deleted it. Its record stays, and js itself
# still lists it.
HIDDEN = "acp-deleted"
PAGE = 50
TITLE_CHARS = 80
# The user's own words in a prompt a client wrote around them, and what js puts in front.
_USER = re.compile(r"<(user[\w-]*)>(.*?)</\1>", re.DOTALL)
_SKILL = re.compile(r'\s*<skill_content name="[^"]+">.*?</skill_content>\s*', re.DOTALL)


def id_of(folder: str, name: str) -> str:
    """The session id of chat ``name`` in the project directory ``folder``.
    A name js gives by the clock is the same in two projects."""
    return name if ACP_NAME.fullmatch(name) else f"{folder}/{name}"


def marker(cwd: Path | None, session_id: str) -> Path:
    """The directory of the chat ``session_id`` (`id_of`); one that names no
    project is in ``cwd``'s. Its `model` and `attachments/` sit beside its
    record."""
    folder, named, name = session_id.rpartition("/")
    good = session_store.is_folder_name(folder) and session_store.name_problem(folder) is None if named else (
        ACP_NAME.fullmatch(name))
    if not good or session_store.name_problem(name) is not None:
        raise RequestError.invalid_params({"message": "Invalid session ID"})
    return (paths.sessions_root() / folder if named else session_store.project_folder(cwd)) / name


def find(session_id: str) -> Path | None:
    """The chat of a session this process has not opened. A `session/new` name
    is in one project only, whichever it is."""
    if "/" in session_id:
        return marker(None, session_id)
    return next((chat for folder in session_store.folders()
                 if ACP_NAME.fullmatch(session_id) and (chat := folder / session_id).is_dir()), None)


def _shown(row: dict) -> bool:
    """Whether ``row`` of the index is a chat the user had, here or in the
    REPL, rather than a subagent's or a script's."""
    name = row["name"]
    return (bool(row.get("user_turns") and row.get("cwd")) and not row.get("archived")
            and Path(row["path"]).parent.parent.name == row["folder"]
            and (bool(ACP_NAME.fullmatch(name)) or not row.get("job_id")
                 and "repl" in (row.get("mode"), session_store.chat_kind(name)))
            and not (Path(row["path"]).parent / HIDDEN).exists())


def listed(cwd: str | None, cursor: str | None) -> acp.ListSessionsResponse:
    """A page of the user's chats, the newest first, of ``cwd`` when given."""
    try:
        before = float(cursor) if cursor else float("inf")
    except ValueError as exc:
        raise RequestError.invalid_params({"message": "Invalid cursor"}) from exc
    cwd = cwd and str(Path(cwd).resolve())
    session_index.catch_up()
    rows = [row for row in session_binary.run_json(["list", "--home", str(paths.home())])
            if row["mtime"] < before and (cwd is None or row.get("cwd") == cwd) and _shown(row)]
    page = sorted(rows, key=lambda row: -row["mtime"])[:PAGE]
    return acp.ListSessionsResponse(
        sessions=[acp.SessionInfo(
            session_id=id_of(row["folder"], row["name"]), cwd=row["cwd"], title=row.get("title") or _first_words(Path(row["path"])),
            updated_at=datetime.fromtimestamp(row["mtime"], UTC).isoformat()) for row in page],
        next_cursor=repr(page[-1]["mtime"]) if len(rows) > PAGE else None)


def _first_words(session_file: Path) -> str | None:
    """The first line the user wrote in a chat with no title."""
    text = next((words for message in memory.retained_messages(session_file)
                 if message.get("role") == "user" and (words := _words(message))), "")
    if (inside := _USER.search(text)) is not None:
        text = inside.group(2)
    line = next((line for line in map(str.strip, text.splitlines()) if line), "")
    return line if len(line) <= TITLE_CHARS else line[:TITLE_CHARS - 1].rstrip() + "…"


def _words(message: dict) -> str:
    """What the user or the model says in ``message``, without what js added."""
    if history_record.author(message):
        return ""
    text, attached = chat_title._content_text(history_record.said(message))
    text = _SKILL.sub("", chat_title._NOTES.sub("", text)).strip() or (
        f"/skill {name}" if (name := skills.user_invoked_skill(message.get("content"))) else "")
    return "\n".join([*([text] if text else []), *(f"[{name}]" for name in attached)])


def hide(chat: Path) -> None:
    """Take a chat off the list; one that nothing was said in goes away."""
    if not chat.is_dir():
        return
    (chat / HIDDEN).touch()
    if not session_store.session_file_of(chat).exists():
        for name in (HIDDEN, "model"):
            (chat / name).unlink(missing_ok=True)
        if not any(chat.iterdir()):
            chat.rmdir()


def fork(chat: Path, copy: Path, cwd: Path) -> None:
    """Make ``copy`` a chat with all that was said in ``chat``."""
    last = None
    if (record_file := session_store.session_file_of(chat)).exists():
        with session_store.journal(record_file) as stream:
            for _, _, record in session_store.records(stream) if stream is not None else ():
                if record is not None and record.get("kind") == "message" and session_store.on_path(record):
                    last = record["id"]
    copy.parent.mkdir(parents=True, exist_ok=True)
    if last is None:
        copy.mkdir()
    else:
        start = session_catalog.first_metadata(record_file) or {}
        branch = session_catalog.branch_session(record_file, last, cwd=cwd, agent=start.get("agent"), mode="-p")
        _own_attachments(chat, copy, branch)
        shutil.move(session_store.chat_of(branch), copy)
    if (chat / "model").exists():
        shutil.copyfile(chat / "model", copy / "model")


def _own_attachments(chat: Path, copy: Path, branch: Path) -> None:
    """Give ``branch``, which becomes ``copy``, the files attached in ``chat``.
    A message names one by its whole path, so the branch's names its own."""
    if not (chat / "attachments").is_dir():
        return
    theirs, ours = (json.dumps(f"{each.resolve()}/attachments/")[1:-1] for each in (chat, copy))
    record = branch.read_text(encoding="utf-8")
    if theirs in record:
        shutil.copytree(chat / "attachments", session_store.chat_of(branch) / "attachments", dirs_exist_ok=True)
        branch.write_text(record.replace(theirs, ours), encoding="utf-8")


async def replay(chat: Path, updates: TurnUpdates) -> None:
    """Tell a client the whole chat, a compaction's older messages too."""
    results: dict[Any, dict] = {}
    messages = memory.retained_messages(session_store.session_file_of(chat))
    for message in messages:
        if message.get("role") == "tool":
            results[message.get("tool_call_id")] = message
    for message in messages:
        role = message.get("role")
        if role == "user" and (words := _words(message)):
            await updates.send(acp.UserMessageChunk(content=acp.TextContentBlock(text=words), message_id=str(uuid4())))
        elif role == "assistant":
            await _reply(message, results, updates)


def _called(name: str, args: Any) -> tuple[str, Any]:
    """The tool a saved call ran: one reached through tool_discovery's `call`
    is that tool's own call, as it is while a turn runs."""
    given = headless._arguments(args)
    if name == DISCOVERY_TOOL_NAME and isinstance(given, dict) and given.get("call"):
        return str(given["call"]).strip(), given.get("arguments") or {}
    return name, args


async def _reply(message: dict, results: dict[Any, dict], updates: TurnUpdates) -> None:
    updates._next_message()
    thought = message.get("reasoning_content") or "\n\n".join(
        part.get("text") or part.get("thinking") or ""
        for part in message.get("reasoning_parts") or message.get("reasoning_blocks") or ())
    await updates.emit({"type": "reasoning", "delta": thought})
    await updates.emit({"type": "text", "delta": _words(message)})
    for call in message.get("tool_calls") or ():
        function = call.get("function") or {}
        name, args = _called(str(function.get("name") or ""), function.get("arguments"))
        result = results.get(call.get("id"), {}).get("content") or ""
        made = await updates.start_tool({"id": call.get("id"), "name": name, "arguments": args})
        made.workers_due = 0  # its subagents have long ended
        text, _failed = headless.result_text(result)
        ok = headless.tool_result_summary(result, name, headless._arguments(args))["ok"]
        await updates.emit({"type": "call_done", "id": call.get("id"), "ok": ok, "text": text})
