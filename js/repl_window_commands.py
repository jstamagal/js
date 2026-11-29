"""The REPL's /window: ircII's window ops over the screen's windows
(`screen.Windows`) and the subagents in them (`subagent_windows`).

`/window` takes a chain of ops, run in order on the current window, as ircII
does: `/window new hide`, `/window 3 kill`. An op may be shortened to any
prefix that names one op, that names one op every other match starts with,
or that a short op claims (`k` is kill, `h` is hide). A bare number or window
name makes that window current. With no ops it lists the windows as the tree
of who started whom. `/window keys` lists every window key as the keymap
binds it and every op, from `keys.WINDOW_KEYS` and `OPS`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import config as config_mod, keys as keys_mod, messages as msgs, text_layout
from .config import Config
from .repl_job_commands import _on_loop
from .repl_state import Command, ReplState
from .screen import Windows

# What an op's argument is: a window (number or name), a whole number, a
# name, an agent, or a closed window (its place in /window closed, or a name).
WINDOW, NUMBER, NAME, AGENT, CLOSED = "window", "number", "name", "agent", "closed"
_ARG_WORDS = {WINDOW: msgs.WINDOW_ARG_WINDOW, NUMBER: msgs.WINDOW_ARG_NUMBER,
              NAME: msgs.WINDOW_ARG_NAME, AGENT: msgs.WINDOW_ARG_AGENT, CLOSED: msgs.WINDOW_ARG_CLOSED}
_PLACEHOLDERS = {WINDOW: msgs.WINDOW_PLACEHOLDER_WINDOW, NUMBER: msgs.WINDOW_PLACEHOLDER_NUMBER,
                 NAME: msgs.WINDOW_PLACEHOLDER_NAME, AGENT: msgs.WINDOW_PLACEHOLDER_AGENT,
                 CLOSED: msgs.WINDOW_PLACEHOLDER_NUMBER}

Line = tuple[msgs.Message, dict]


@dataclass
class _Run:
    """What the ops of one /window line act on, and the lines the ops that
    show something gathered on the loop, said once the line has run."""

    windows: Any  # subagent_windows.SubagentWindows
    agent: str
    keymap: keys_mod.Keymap
    lines: list[Line] = field(default_factory=list)

    @property
    def screen(self):
        return self.windows.windows


def _ref(run: _Run, word: str):
    view = run.screen.find(word)
    return view.number if view is not None else None


def _op_list(run: _Run, arg) -> None:
    run.lines += list_lines(run.windows, run.keymap)


def _op_closed(run: _Run, arg) -> None:
    run.lines += closed_lines(run.windows)


def _op_keys(run: _Run, arg) -> None:
    run.lines += key_lines(run.keymap)


def _op_new(run: _Run, arg):
    return run.windows.new(run.agent)


def _op_agent(run: _Run, agent: str):
    return run.windows.set_agent(run.screen.current, agent)


def _op_kill(run: _Run, arg):
    if run.screen.current == 1:
        return msgs.WINDOW_MAIN_STAYS.said()
    run.screen.kill(run.screen.current)
    return None


def _op_kill_others(run: _Run, arg) -> None:
    for number in run.screen.numbers():
        if number not in (1, run.screen.current):
            run.screen.kill(number)


def _op_kill_finished(run: _Run, arg) -> None:
    run.lines.append((msgs.WINDOW_CLEARED, {"windows": msgs.plural(run.windows.close_ended(), "window")}))


def _op_reopen(run: _Run, word: str):
    return run.windows.reopen(word)


def _op_hide(run: _Run, arg):
    if not run.screen.hide():
        return msgs.WINDOW_LAST_ON_SCREEN.said(number=run.screen.current)
    return None


def _op_hide_others(run: _Run, arg) -> None:
    run.screen.hide_others()


def _op_show(run: _Run, number: int):
    run.screen.show(number)


def _op_swap(run: _Run, number: int):
    run.screen.swap(number)


def _op_refnum(run: _Run, number: int):
    run.screen.switch(number)


def _op_goto(run: _Run, place: int):
    visible = run.screen.visible
    if not 1 <= place <= len(visible):
        return msgs.WINDOW_NOT_ON_SCREEN.said(number=place)
    run.screen.switch(visible[place - 1])
    return None


def _op_next(run: _Run, arg) -> None:
    run.screen.cycle(1)


def _op_previous(run: _Run, arg) -> None:
    run.screen.cycle(-1)


def _op_back(run: _Run, arg):
    previous = run.screen.previous
    if previous is None or not run.screen.switch(previous):
        return msgs.WINDOW_NO_BACK.said()
    return None


def _op_up(run: _Run, arg):
    if not run.screen.up():
        return msgs.WINDOW_NO_PARENT.said()
    return None


def _op_name(run: _Run, name: str):
    if name == "-":
        run.screen.view().name = ""
        return None
    if name.isdigit():
        return msgs.WINDOW_NAME_DIGITS.said(name=name)
    holder = run.screen.find(name)
    if holder is not None and holder.number != run.screen.current:
        return msgs.WINDOW_NAME_TAKEN.said(number=holder.number, name=name)
    run.screen.view().name = name
    run.screen.invalidate()
    return None


def _op_number(run: _Run, number: int):
    if not run.screen.renumber(number):
        return msgs.WINDOW_NUMBER_ONE.said()
    return None


def _op_move(run: _Run, step: int) -> None:
    run.screen.move(step)


def _op_grow(run: _Run, rows: int) -> None:
    run.screen.resize(by=rows)


def _op_shrink(run: _Run, rows: int) -> None:
    run.screen.resize(by=-rows)


def _op_size(run: _Run, rows: int) -> None:
    run.screen.resize(rows)


def _op_balance(run: _Run, arg) -> None:
    run.screen.balance()


@dataclass(frozen=True)
class Op:
    """One /window op: the argument it takes (None for none), what it does,
    what `/window keys` says of it, and whether a prefix it shares with other
    ops is its (``short``: ircII's `k` for kill)."""

    arg: str | None
    run: Callable[[_Run, Any], Any]
    doc: msgs.Message
    short: bool = False


# Every op, in the order `/window keys` lists them.
OPS: dict[str, Op] = {
    "list": Op(None, _op_list, msgs.WINDOW_OP_LIST),
    "new": Op(None, _op_new, msgs.WINDOW_OP_NEW),
    "agent": Op(AGENT, _op_agent, msgs.WINDOW_OP_AGENT),
    "kill": Op(None, _op_kill, msgs.WINDOW_OP_KILL, short=True),
    "kill_others": Op(None, _op_kill_others, msgs.WINDOW_OP_KILL_OTHERS),
    "kill_finished": Op(None, _op_kill_finished, msgs.WINDOW_OP_KILL_FINISHED),
    "closed": Op(None, _op_closed, msgs.WINDOW_OP_CLOSED),
    "reopen": Op(CLOSED, _op_reopen, msgs.WINDOW_OP_REOPEN),
    "hide": Op(None, _op_hide, msgs.WINDOW_OP_HIDE, short=True),
    "hide_others": Op(None, _op_hide_others, msgs.WINDOW_OP_HIDE_OTHERS),
    "show": Op(WINDOW, _op_show, msgs.WINDOW_OP_SHOW),
    "swap": Op(WINDOW, _op_swap, msgs.WINDOW_OP_SWAP),
    "refnum": Op(WINDOW, _op_refnum, msgs.WINDOW_OP_REFNUM, short=True),
    "goto": Op(NUMBER, _op_goto, msgs.WINDOW_OP_GOTO),
    "next": Op(None, _op_next, msgs.WINDOW_OP_NEXT),
    "previous": Op(None, _op_previous, msgs.WINDOW_OP_PREVIOUS),
    "back": Op(None, _op_back, msgs.WINDOW_OP_BACK),
    "up": Op(None, _op_up, msgs.WINDOW_OP_UP),
    "name": Op(NAME, _op_name, msgs.WINDOW_OP_NAME),
    "number": Op(NUMBER, _op_number, msgs.WINDOW_OP_NUMBER),
    "move": Op(NUMBER, _op_move, msgs.WINDOW_OP_MOVE),
    "grow": Op(NUMBER, _op_grow, msgs.WINDOW_OP_GROW),
    "shrink": Op(NUMBER, _op_shrink, msgs.WINDOW_OP_SHRINK),
    "size": Op(NUMBER, _op_size, msgs.WINDOW_OP_SIZE),
    "balance": Op(None, _op_balance, msgs.WINDOW_OP_BALANCE),
    "keys": Op(None, _op_keys, msgs.WINDOW_OP_KEYS),
}


def match_op(word: str) -> tuple[str | None, list[str]]:
    """The op ``word`` names, and the ops it could be: an exact name, else
    the one short op among the prefix matches, else the one prefix match
    that every other match starts with."""
    word = word.lower()
    if word in OPS:
        return word, [word]
    matches = [op for op in OPS if op.startswith(word)]
    short = [op for op in matches if OPS[op].short]
    if len(short) == 1:
        return short[0], matches
    shortest = min(matches, key=len) if matches else None
    if shortest is not None and all(op.startswith(shortest) for op in matches):
        return shortest, matches
    return None, matches


def _parse(words: list[str], screen) -> tuple[list[tuple[str, Any]], msgs.Said | None]:
    """The ops of a /window line with their arguments, or why it does not parse."""
    steps: list[tuple[str, Any]] = []
    i = 0
    while i < len(words):
        word = words[i]
        i += 1
        op, matches = (word.lower(), [word]) if word.lower() in OPS else (None, [])
        if op is None:
            view = screen.find(word)
            if view is not None or word.isdigit():
                steps.append(("refnum", word))
                continue
            op, matches = match_op(word)
        if op is None:
            if matches:
                return steps, msgs.WINDOW_AMBIGUOUS_OP.said(op=word, ops=", ".join(matches))
            return steps, msgs.WINDOW_UNKNOWN_OP.said(op=word, ops=" ".join(OPS))
        kind = OPS[op].arg
        if kind is None:
            steps.append((op, None))
            continue
        if i >= len(words):
            return steps, msgs.WINDOW_OP_NEEDS.said(op=op, what=_ARG_WORDS[kind].words())
        arg = words[i]
        i += 1
        if kind == NUMBER:
            try:
                arg = int(arg)
            except ValueError:
                return steps, msgs.WINDOW_OP_NEEDS.said(op=op, what=_ARG_WORDS[kind].words())
        elif kind == AGENT:
            try:
                config_mod.validate_agent_id(arg)
            except ValueError as exc:
                return steps, msgs.COMMAND_REFUSED.said(error=str(exc))
        steps.append((op, arg))
    return steps, None


def _apply(run: _Run, steps: list[tuple[str, Any]]) -> msgs.Said | None:
    """Run ``steps`` in order; the first refusal stops the rest."""
    for op, arg in steps:
        if OPS[op].arg == WINDOW or op == "refnum":
            number = _ref(run, arg)
            if number is None:
                return msgs.NO_SUCH_WINDOW.said(number=arg)
            arg = number
        refused = OPS[op].run(run, arg)
        if refused is not None:
            return refused
    return None


# --- what the ops that show something say --------------------------------

def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - text_layout.cells(text))


def _elide(text: str, room: int) -> str:
    """``text`` in at most ``room`` cells, cut short with an ellipsis."""
    if text_layout.cells(text) <= room:
        return text
    if room <= 1:
        return ""
    return text[:text_layout.cut_points(text, room - 1, words=False)[0]] + "…"


# The cells each level of the tree takes.
_TREE_LEVEL = 3


def _tree(last: tuple[bool, ...]) -> str:
    """A row's branch glyphs from whether it and each window above it is the
    last under its parent."""
    if not last:
        return ""
    stems = "".join(_pad("" if done else msgs.WINDOW_TREE_STEM.words(), _TREE_LEVEL) for done in last[:-1])
    return stems + _pad((msgs.WINDOW_TREE_LAST if last[-1] else msgs.WINDOW_TREE_BRANCH).words(), _TREE_LEVEL)


def _who(row: dict) -> str:
    who = row["who"]
    if row.get("started_by"):
        who = msgs.WINDOW_STARTED_BY.words(who=who, parent=row["started_by"])
    if row["name"]:
        who = msgs.WINDOW_NAMED.words(name=row["name"], who=who)
    return who


def _row_lines(rows: list[dict], *, marks: bool = True) -> list[Line]:
    """WINDOW_ROW lines for ``rows``, in columns, each cut to the terminal."""
    width = max(20, text_layout.terminal_width() - 1)
    number_width = max((len(str(row["number"])) for row in rows), default=1)
    whos = [_tree(row.get("last", ())) + _who(row) for row in rows]
    who_width = min(max((text_layout.cells(who) for who in whos), default=0), width * 2 // 5)
    states = [row["state"] + (msgs.WINDOW_VISIBLE.words() if row["visible"] else "") for row in rows]
    state_width = max((text_layout.cells(state) for state in states), default=0)
    lines: list[Line] = []
    for row, state in zip(rows, states, strict=True):
        mark = ((msgs.WINDOW_MARK_CURRENT.words() if row["current"]
                 else msgs.WINDOW_MARK_ACTIVE.words() if row["active"] else " ") if marks else "")
        tree = _tree(row.get("last", ()))
        room = max(1, who_width - text_layout.cells(tree))
        who = _pad(_elide(_who(row), room), room)
        doing = row["doing"] + "  " if row["doing"] else ""
        if doing or row["task"]:
            state = _pad(state, state_width)
        number = str(row["number"]).rjust(number_width)
        used = text_layout.cells(f"{number}{mark} {tree}{who}  {state}  {doing}")
        task = _elide(row["task"], width - used) if row["task"] else ""
        lines.append((msgs.WINDOW_ROW, {"number": number, "mark": mark, "tree": tree, "who": who,
                                        "state": state, "doing": doing, "task": task}))
    return lines


def _counts(rows: list[dict]) -> str:
    kinds = [("running", msgs.WINDOW_COUNT_RUNNING), ("ended", msgs.WINDOW_COUNT_ENDED),
             ("new", msgs.WINDOW_COUNT_NEW)]
    counted = [msgs.WINDOW_LIST_COUNT.words(n=n, state=word.words())
               for kind, word in kinds if (n := sum(row["kind"] == kind for row in rows))]
    return (msgs.WINDOW_LIST_AGENTS.words(counts=", ".join(counted)) if counted
            else msgs.WINDOW_LIST_NO_AGENTS.words())


def _keys_of(keymap: keys_mod.Keymap, action: str) -> str:
    sequences = keymap.get(action, ())
    return "/".join(msgs.describe_keys(sequence) for sequence in sequences) or msgs.KEY_UNBOUND


def list_lines(windows: Any, keymap: keys_mod.Keymap) -> list[Line]:
    """The overview: a heading counting the windows and their agents, one
    row per window as the tree of who started whom, how many closed windows
    are kept, and where the window keys are listed."""
    rows = windows.rows()
    screen = windows.windows
    lines: list[Line] = [(msgs.WINDOW_LIST_HEADING, {
        "count": len(rows), "max": screen.limit(), "visible": len(screen.visible), "states": _counts(rows)})]
    lines += _row_lines(rows)
    if windows.closed_windows:
        lines.append((msgs.WINDOW_LIST_CLOSED, {"windows": msgs.plural(len(windows.closed_windows), "closed window")}))
    sequences = keymap.get("window_keys", ())
    lines.append((msgs.WINDOW_KEYS_HINT_KEY, {"key": msgs.describe_keys(sequences[0])}) if sequences
                 else (msgs.WINDOW_KEYS_HINT, {}))
    return lines


def closed_lines(windows: Any) -> list[Line]:
    """The closed windows kept, newest first, each with its place for
    /window reopen, and where its agent's session is."""
    rows = windows.closed_rows()
    if not rows:
        return [(msgs.WINDOW_NONE_CLOSED, {})]
    lines: list[Line] = [(msgs.WINDOW_CLOSED_HEADING, {"windows": msgs.plural(len(rows), "closed window")})]
    for row, line in zip(rows, _row_lines(rows, marks=False), strict=True):
        lines.append(line)
        if row["session"]:
            lines.append((msgs.WINDOW_CLOSED_SESSION, {"session": row["session"]}))
    return lines


def key_lines(keymap: keys_mod.Keymap) -> list[Line]:
    """Every window key as ``keymap`` binds it, with what it does, then every
    /window op with its argument and what it does. Ctrl-W then each digit
    shows as one row while each digit's key is the one prefix and its digit."""
    digits = [f"window_{n}" for n in range(1, Windows.KEYED + 1)]
    one = [keymap.get(name, ()) for name in digits]
    prefixes = {sequences[0][:-1] for sequences in one if len(sequences) == 1}
    collapsed = (all(len(sequences) == 1 and sequences[0][-1] == str(n) for n, sequences in enumerate(one, 1))
                 and len(prefixes) == 1)
    key_rows: list[tuple[str, str]] = []
    for name in keys_mod.WINDOW_KEYS:
        if name in digits and collapsed:
            if name == digits[0]:
                key_rows.append((msgs.WINDOW_KEY_RANGE.words(first=msgs.describe_keys(one[0][0]),
                                                             last=msgs.describe_keys(one[-1][0])),
                                 msgs.WINDOW_KEY_DIGITS.words()))
            continue
        key_rows.append((_keys_of(keymap, name), keys_mod.ACTION_BY_NAME[name].doc))
    op_rows = [(msgs.WINDOW_OP_BARE.words(), msgs.WINDOW_OP_REFNUM.words())]
    op_rows += [(" ".join(filter(None, (name, _PLACEHOLDERS[op.arg].words() if op.arg else ""))), op.doc.words())
                for name, op in OPS.items()]
    width = max(text_layout.cells(usage) for usage, _doc in key_rows + op_rows)
    lines: list[Line] = [(msgs.WINDOW_KEYS_HEADING, {})]
    lines += [(msgs.WINDOW_KEY_ROW, {"keys": _pad(usage, width), "doc": doc}) for usage, doc in key_rows]
    lines.append((msgs.WINDOW_OPS_HEADING, {}))
    lines += [(msgs.WINDOW_OP_ROW, {"usage": _pad(usage, width), "doc": doc}) for usage, doc in op_rows]
    return lines


def say_lines(lines: list[Line]) -> None:
    for message, fields in lines:
        msgs.say(message, **fields)


def keymap_of(state: ReplState | None) -> keys_mod.Keymap:
    keymap = getattr(state, "keymap", None)
    return keymap if keymap is not None else keys_mod.default_keymap()


def _cmd_window(arg: str, state: ReplState, cfg: Config) -> msgs.Said | None:
    """`/window [op [arg]]...`: the ops in order (see `OPS`); bare, `list`."""
    windows = state.windows
    words = arg.split() or ["list"]
    if windows is None:
        if [word.lower() for word in words] == ["keys"]:
            say_lines(key_lines(keymap_of(state)))
            return None
        msgs.say(msgs.REPL_ONLY, command="/window")
        return None
    steps, refused = _parse(words, windows.windows)
    if refused is not None:
        return refused
    agent = state.config_for_turn(cfg).agent_id if any(op == "new" for op, _ in steps) else ""
    run = _Run(windows, agent, keymap_of(state))
    refused = _on_loop(lambda: _apply(run, steps))
    say_lines(run.lines)
    return refused


COMMANDS: dict[str, Command] = {
    "window": Command(_cmd_window, "window [op [arg]]...", msgs.CMD_WINDOW),
}
