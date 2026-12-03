"""Persistent PTY sessions and terminal screen images."""

from __future__ import annotations

import atexit
import codecs
import json
import os
import re
import signal
import threading
import time
from pathlib import Path
from typing import Any

from .. import jail, paranoid, paths
from . import fs
from .core import Tool, ToolContext
from .descriptions import load_description
from .presentation import Presentation
from .results import truncate
from .sanitize import int_or_default, text_or_default

_KEY_SEQUENCES = {
    "enter": "\r",
    "tab": "\t",
    "esc": "\x1b",
    "backspace": "\x7f",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "pgup": "\x1b[5~",
    "pgdn": "\x1b[6~",
    "delete": "\x1b[3~",
    "shift-tab": "\x1b[Z",
    "f1": "\x1bOP",
    "f2": "\x1bOQ",
    "f3": "\x1bOR",
    "f4": "\x1bOS",
    "f5": "\x1b[15~",
    "f6": "\x1b[17~",
    "f7": "\x1b[18~",
    "f8": "\x1b[19~",
    "f9": "\x1b[20~",
    "f10": "\x1b[21~",
    "f11": "\x1b[23~",
    "f12": "\x1b[24~",
}

def _key_sequence(token: str, application_cursor: bool = False) -> str:
    name = token.lower()
    if name.startswith("alt-") and len(token) > 4:
        return "\x1b" + _key_sequence(token[4:], application_cursor)
    if len(name) == 6 and name.startswith("ctrl-") and "a" <= name[-1] <= "z":
        return chr(ord(name[-1]) - ord("a") + 1)
    if name == "comma":
        return ","
    value = _KEY_SEQUENCES.get(name, token)
    if application_cursor and name in {"up", "down", "right", "left", "home", "end"}:
        return "\x1bO" + value[-1]
    return value


_FONT_CANDIDATES = (
    "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-Regular.ttf",
    "/usr/share/fonts/TTF/GeistMono[wght].ttf",
    "/usr/share/fonts/roboto/RobotoMono-Light.otf",
    "/usr/share/fonts/TTF/VictorMono[wght].ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
)

_ANSI_RGB = {
    "black": (0, 0, 0),
    "red": (205, 49, 49),
    "green": (13, 188, 121),
    "brown": (229, 229, 16),
    "yellow": (229, 229, 16),
    "blue": (36, 114, 200),
    "magenta": (188, 63, 188),
    "cyan": (17, 168, 205),
    "white": (229, 229, 229),
    "brightblack": (102, 102, 102),
    "brightred": (241, 76, 76),
    "brightgreen": (35, 209, 139),
    "brightyellow": (245, 245, 67),
    "brightblue": (59, 142, 234),
    "brightmagenta": (214, 112, 214),
    "brightcyan": (41, 184, 219),
    "brightwhite": (255, 255, 255),
}

_BACKGROUND = (12, 12, 12)
_FOREGROUND = (222, 222, 222)
_CURSOR_COLOUR = (255, 255, 255)
_LIVE_CHILDREN: set[Any] = set()
_LIVE_STATES: dict[int, dict[str, Any]] = {}


def _colour(name: str, fallback: tuple[int, int, int], palette=None) -> tuple[int, int, int]:
    if not name or name == "default":
        return fallback
    named = (_ANSI_RGB if palette is None else palette).get(name)
    if named is not None:
        return named
    if re.fullmatch(r"[0-9a-fA-F]{6}", name):
        return tuple(int(name[index:index + 2], 16) for index in (0, 2, 4))
    return fallback


def _render_lines(screen: Any) -> list[str]:
    return [line.rstrip() for line in screen.display]


_HIGHLIGHTS_MAX = 40


def _highlighted(screen: Any) -> list[dict[str, Any]]:
    """Runs of text drawn in reverse video or on a coloured background: the
    selected item of a menu, list or dialog, which plain lines cannot show."""
    runs: list[dict[str, Any]] = []
    for y in range(screen.lines):
        row = screen.buffer[y]
        x = 0
        while x < screen.columns:
            char = row[x]
            mark = (char.reverse, char.bg) if char.reverse or char.bg != "default" else None
            if mark is None:
                x += 1
                continue
            start = x
            while x < screen.columns and (row[x].reverse, row[x].bg) == mark:
                x += 1
            text = "".join(row[col].data for col in range(start, x)).strip()
            # Whole-width bars (a status line, a dialog's backdrop) are layout, not a selection.
            if text and x - start < screen.columns:
                runs.append({"row": y, "col": start, "text": text})
                if len(runs) >= _HIGHLIGHTS_MAX:
                    return runs
    return runs


def _report(payload: dict[str, Any], context: ToolContext) -> str:
    return truncate(json.dumps(payload, indent=2), context)


_ALT_SCREEN_MODES = {"47", "1047", "1049"}


class _TerminalStream:
    """Preserve secondary DA queries which pyte treats as primary DA, and give
    the screen the alternate buffer pyte lacks: DECSET 1049 (47, 1047) saves
    the main screen and clears it, DECRST puts it back, so a TUI that exits
    (vim :q, less, fzf) leaves the shell screen it found."""

    def __init__(self, screen: Any) -> None:
        import pyte

        self.screen = screen
        self.stream = pyte.Stream(screen)
        self.pending = ""
        self.saved_main: tuple[dict[int, dict[int, Any]], Any] | None = None

    def _alt_screen(self, enter: bool) -> None:
        screen = self.screen
        if enter:
            if self.saved_main is None:
                rows = {y: dict(row) for y, row in screen.buffer.items()}
                self.saved_main = (rows, (screen.cursor.x, screen.cursor.y))
            screen.erase_in_display(2)
        elif self.saved_main is not None:
            rows, (x, y) = self.saved_main
            self.saved_main = None
            screen.buffer.clear()
            for row_index, row in rows.items():
                if row_index < screen.lines:
                    screen.buffer[row_index].update(
                        {col: char for col, char in row.items() if col < screen.columns})
            screen.cursor_position(min(y, screen.lines - 1) + 1, min(x, screen.columns - 1) + 1)
        screen.dirty.update(range(screen.lines))

    def _private_mode(self, sequence: str, output: list[str]) -> bool:
        """Handle a complete ``ESC [ ? Pm h|l``: alternate-screen modes here,
        the rest passed on to pyte. False when it is not such a sequence."""
        final = sequence[-1]
        params = sequence[3:-1]
        if final not in "hl" or not params or not all(c in "0123456789;" for c in params):
            return False
        modes = [mode for mode in params.split(";") if mode]
        if not any(mode in _ALT_SCREEN_MODES for mode in modes):
            return False
        self.stream.feed("".join(output))
        output.clear()
        rest = [mode for mode in modes if mode not in _ALT_SCREEN_MODES]
        self._alt_screen(final == "h")
        if rest:
            self.stream.feed(f"\x1b[?{';'.join(rest)}{final}")
        return True

    def feed(self, text: str) -> None:
        output = []
        for char in text:
            if not self.pending:
                if char == "\x1b":
                    self.pending = char
                else:
                    output.append(char)
                continue
            self.pending += char
            if self.pending in {"\x1b[", "\x1b[>", "\x1b[?"}:
                continue
            if self.pending.startswith("\x1b[?") and len(self.pending) < 64:
                if char in "0123456789;":
                    continue
                if self._private_mode(self.pending, output):
                    self.pending = ""
                    continue
            if self.pending.startswith("\x1b[>"):
                params = self.pending[3:]
                if len(params) < 128 and params and all(c in "0123456789;" for c in params):
                    continue
                if char == "c" and params[:-1] in {"", "0"}:
                    self.stream.feed("".join(output))
                    output.clear()
                    self.screen.write_process_input("\x1b[>0;0;0c")
                    self.pending = ""
                    continue
            output.append(self.pending)
            self.pending = ""
        self.stream.feed("".join(output))


def _make_screen(width: int, height: int, send=None) -> Any:
    import pyte

    screen = pyte.Screen(width, height)
    if send is not None:
        screen.write_process_input = lambda text: send(text.encode("utf-8"))
    # pyte passes private=True to every CSI handler, but only these handlers
    # implement private variants. Unsupported private commands are no-ops.
    private_handlers = {
        "set_mode", "reset_mode", "erase_in_display", "erase_in_line",
        "report_device_attributes",
    }

    def standard_only(handler):
        def dispatch(*params, private=False):
            if not private:
                return handler(*params)
        return dispatch

    for name in set(pyte.Stream.csi.values()) - private_handlers:
        setattr(screen, name, standard_only(getattr(screen, name)))
    return screen


def _read_terminal(state: dict[str, Any]) -> None:
    """The session's sole PTY reader; retain only the rendered screen."""
    import pexpect

    changed = state["changed"]
    try:
        while not state["reader_stop"].is_set():
            try:
                chunk = state["child"].read_nonblocking(size=65536, timeout=0.05)
            except pexpect.TIMEOUT:
                chunk = b""
            except (pexpect.EOF, OSError):
                break
            with changed:
                if chunk:
                    text = state["decoder"].decode(chunk)
                    if text:
                        state["stream"].feed(text)
                state["read_generation"] += 1
                changed.notify_all()
    except Exception as exc:
        with changed:
            state["reader_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        with changed:
            try:
                tail = state["decoder"].decode(b"", final=True)
                if tail:
                    state["stream"].feed(tail)
            except Exception as exc:
                state["reader_error"] = f"{type(exc).__name__}: {exc}"
            state["reader_done"] = True
            changed.notify_all()
        if state["reader_stop"].is_set():
            try:
                state["child"].close(force=True)
            except Exception:
                pass
            _LIVE_CHILDREN.discard(state["child"])
            _LIVE_STATES.pop(id(state["child"]), None)


def _drain(state: dict[str, Any], wait_ms: int, wait_for: re.Pattern[str] | None = None) -> None:
    """Let output arrive for ``wait_ms``; with ``wait_for``, stop as soon as
    the screen shows a match."""
    # Only the reader thread touches the PTY or incremental decoder.
    deadline = time.monotonic() + max(0, wait_ms) / 1000.0
    changed = state["changed"]

    def shown() -> bool:
        return wait_for is not None and bool(wait_for.search("\n".join(_render_lines(state["screen"]))))

    with changed:
        generation = state["read_generation"]
        changed.wait_for(
            lambda: state["reader_done"] or state["read_generation"] != generation,
            timeout=0.15,
        )
        while not state["reader_done"] and not shown():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            changed.wait(timeout=remaining)


def _observe(
    state: dict[str, Any], session: str, did: str, wait_ms: int, context: ToolContext,
    wait_for: re.Pattern[str] | None = None,
) -> str:
    _drain(state, wait_ms, wait_for)
    child = state["child"]
    with state["changed"]:
        screen = state["screen"]
        lines = _render_lines(screen)
        payload: dict[str, Any] = {
            "session": session,
            "did": did,
            "lines": lines,
            "nonblank_lines": sum(1 for line in lines if line.strip()),
            "cursor": [screen.cursor.y, screen.cursor.x],
            "still_running": child.isalive(),
        }
        highlighted = _highlighted(screen)
        if highlighted:
            payload["highlighted"] = highlighted
        if state["stream"].saved_main is not None:
            payload["alternate_screen"] = True
        if wait_for is not None:
            payload["wait_for"] = {"pattern": wait_for.pattern, "matched": bool(
                wait_for.search("\n".join(lines)))}
        previous = state.get("previous_lines")
        if previous is not None:
            changed = sum(1 for before, after in zip(previous, lines, strict=False) if before != after)
            payload["lines_changed"] = changed
            payload["screen_responded"] = changed > 0
        state["previous_lines"] = lines
        if state.get("reader_error"):
            payload["reader_error"] = state["reader_error"]

    if not child.isalive():
        _LIVE_CHILDREN.discard(child)
        try:
            child.wait()
        except Exception:
            pass
        payload["exit_status"] = child.exitstatus
        payload["signal_status"] = child.signalstatus
    payload["reading"] = (
        'lines is the rendered terminal screen. nonblank_lines=0 means the user sees nothing. lines_changed and screen_responded compare this screen with the most recent observation: for send they describe change during the wait window after the sent keys, not proof the keys caused it; for look they describe passive change since the prior observation. terminal_snapshot updates that comparison baseline before a later send. still_running is normal for a TUI and suspicious for a one-shot command. Use terminal_snapshot to inspect layout and colour.'
    )
    return _report(payload, context)


def _stop_state(state: dict[str, Any]) -> None:
    child = state["child"]
    state["reader_stop"].set()
    try:
        if child.isalive():
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                child.kill(signal.SIGTERM)
            time.sleep(0.15)
        if child.isalive():
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except OSError:
                child.kill(signal.SIGKILL)
    except Exception:
        pass
    finally:
        state["reader"].join(timeout=1)
        # A delayed reader closes its own fd after it leaves the read loop.
        if not state["reader"].is_alive():
            try:
                child.close(force=True)
            except Exception:
                pass
            _LIVE_CHILDREN.discard(child)
            _LIVE_STATES.pop(id(child), None)


def close_terminal_sessions(context: ToolContext) -> None:
    for state in list(context.terminal_sessions.values()):
        _stop_state(state)
    context.terminal_sessions.clear()


def _jail_refusal(state: dict[str, Any], session: str, context: ToolContext) -> str | None:
    if state.get("jail") == jail.shape(context):
        return None
    context.terminal_sessions.pop(session, None)
    _stop_state(state)
    return (f'ERROR: terminal session {session!r} was started under other jail settings (JAIL_BIND, JAIL_HIDE, JAIL_ENV, PARANOID_MODE or SHELL_ENV_KEEP) and is stopped; start it again')


def _cleanup_live_children() -> None:
    for state in list(_LIVE_STATES.values()):
        _stop_state(state)


atexit.register(_cleanup_live_children)


def terminal_session(
    action: str,
    session: str | None = "main",
    command: str | None = "",
    keys: str | None = "",
    cwd: str | None = "",
    wait_ms: int | None = 700,
    cols: int | None = None,
    rows: int | None = None,
    context: ToolContext | None = None,
    text: str | None = "",
    wait_for: str | None = "",
) -> str:
    """Start, drive, inspect, stop, or list a persistent PTY session."""
    if context is None:
        return "ERROR: missing ToolContext"
    try:
        import pexpect
        __import__("pyte")
    except ImportError as exc:
        return f"ERROR: terminal dependency is missing: {exc.name}"

    action = text_or_default(action).strip().lower()
    session = text_or_default(session, "main").strip() or "main"
    command = text_or_default(command)
    keys = text_or_default(keys)
    text = text_or_default(text)
    pattern = text_or_default(wait_for)
    try:
        wait_re = re.compile(pattern, re.MULTILINE) if pattern else None
    except re.error as exc:
        return f"ERROR: wait_for is not a valid regular expression: {exc}"
    # Waiting for text may take long (a build, an install); a plain wait stays short.
    wait = min(int_or_default(wait_ms, 700, minimum=0), 120_000 if wait_re else 10_000)
    cols_supplied = cols is not None
    rows_supplied = rows is not None
    width = min(int_or_default(cols, context.terminal_cols, minimum=1), 400)
    height = min(int_or_default(rows, context.terminal_rows, minimum=1), 200)
    sessions = context.terminal_sessions

    if action not in ("start", "resize") and (cols_supplied or rows_supplied):
        return "ERROR: cols and rows apply only to action=start and action=resize"

    if action == "list":
        return _report(
            {
                "sessions": [
                    {
                        "session": name,
                        "command": state["command"],
                        "cwd": str(state["cwd"]),
                        "alive": state["child"].isalive(),
                    }
                    for name, state in sorted(sessions.items())
                ]
            },
            context,
        )

    if action == "start":
        if not command.strip():
            return "ERROR: action=start requires command"
        workdir = context.resolve_path(cwd) if cwd else context.cwd.resolve()
        if not workdir.is_dir():
            return f"ERROR: no such directory: {workdir}"
        shell = context.terminal_shell_program or os.environ.get("SHELL") or "/bin/sh"
        env = dict(os.environ)
        if jail.active() is not None:
            # In the jail the command gets all of js's environment with
            # PARANOID_MODE off, else the names in SHELL_ENV_KEEP.
            env = paranoid.tool_environment(context, context.shell_env_allow)
        elif not context.terminal_environment_inherit:
            env = {key: os.environ[key] for key in context.shell_env_allow if key in os.environ}
        env.update({"TERM": "xterm-256color", "COLUMNS": str(width), "LINES": str(height)})
        argv = jail.wrap([shell, "-c", command], context, cwd=workdir, env=env,
                         extra_ro=(Path(shell),))
        try:
            child = pexpect.spawn(
                argv[0],
                argv[1:],
                cwd=str(workdir),
                dimensions=(height, width),
                timeout=None,
                encoding=None,
                env=env,
            )
        except (OSError, pexpect.ExceptionPexpect) as exc:
            return f"ERROR: could not start terminal command: {type(exc).__name__}: {exc}"
        write_lock = threading.Lock()

        def send(data):
            with write_lock:
                return child.send(data)

        screen = _make_screen(width, height, send)
        replacement = {
            "send": send,
            "changed": threading.Condition(threading.RLock()),
            "reader_stop": threading.Event(),
            "reader_done": False,
            "read_generation": 0,
            "child": child,
            "screen": screen,
            "stream": _TerminalStream(screen),
            # One incremental decoder per session: a code point split across two
            # read_nonblocking chunks is carried into the next chunk instead of
            # being replaced.
            "decoder": codecs.getincrementaldecoder("utf-8")(errors="replace"),
            "command": command,
            "cwd": workdir,
            "snapshot_n": 0,
            "previous_lines": None,
            # The jail settings it started under (`jail.shape`).
            "jail": jail.shape(context),
        }
        reader = threading.Thread(target=_read_terminal, args=(replacement,),
                                  name=f"js-terminal-{child.pid}", daemon=True)
        replacement["reader"] = reader
        _LIVE_CHILDREN.add(child)
        _LIVE_STATES[id(child)] = replacement
        reader.start()
        old = sessions.get(session)
        if old is not None:
            _stop_state(old)
        sessions[session] = replacement
        return _observe(sessions[session], session, f"started {command}", wait, context, wait_re)

    state = sessions.get(session)
    if state is None:
        return f"ERROR: no terminal session named {session!r}; use action=start first"

    if action != "stop":
        refusal = _jail_refusal(state, session, context)
        if refusal is not None:
            return refusal

    if action == "stop":
        sessions.pop(session, None)
        _stop_state(state)
        return _report({"session": session, "stopped": True}, context)

    if action == "look":
        return _observe(state, session, "looked", wait, context, wait_re)

    if action == "resize":
        if not (cols_supplied or rows_supplied):
            return "ERROR: action=resize requires cols, rows or both"
        if not state["child"].isalive():
            return f"ERROR: terminal session {session!r} has exited"
        with state["changed"]:
            screen = state["screen"]
            new_cols = width if cols_supplied else screen.columns
            new_rows = height if rows_supplied else screen.lines
            screen.resize(new_rows, new_cols)
            # The PTY's size changes too; the kernel sends the program SIGWINCH.
            state["child"].setwinsize(new_rows, new_cols)
        return _observe(state, session, f"resized to {new_cols}x{new_rows}", wait, context, wait_re)

    if action == "send":
        if not state["child"].isalive():
            return f"ERROR: terminal session {session!r} has exited"
        # Flush output that had already arrived before the keys so the comparison
        # the caller reads covers only what lands after the send.
        _drain(state, 0)
        sent: list[str] = []
        with state["changed"]:
            state["previous_lines"] = _render_lines(state["screen"])
            if text:
                state["send"](text.encode("utf-8"))
                sent.append(text)
        for raw_token in keys.split(","):
            if not raw_token:
                continue
            with state["changed"]:
                # pyte stores private modes shifted five bits (DECCKM is 1).
                value = _key_sequence(raw_token, (1 << 5) in state["screen"].mode)
                state["send"](value.encode("utf-8"))
            sent.append(raw_token)
            time.sleep(0.06)
        return _observe(state, session, f"sent {sent}", wait, context, wait_re)

    return f"ERROR: action must be one of start, send, look, resize, stop, list; got {action!r}"


def _draw_screen(
    screen: Any, path: Path, *, font_candidates=_FONT_CANDIDATES,
    palette=None, background=_BACKGROUND, foreground=_FOREGROUND, cursor_colour=_CURSOR_COLOUR,
) -> None:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError as exc:
        raise RuntimeError('terminal_snapshot needs Pillow, the `vision` extra; run `just install`') from exc

    size = 16
    font = None
    for candidate in font_candidates:
        if not Path(candidate).exists():
            continue
        try:
            font = ImageFont.truetype(candidate, size)
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()

    box = font.getbbox("M")
    cell_width = max(1, box[2] - box[0])
    cell_height = int(size * 1.35)
    image = Image.new(
        "RGB",
        (cell_width * screen.columns + 8, cell_height * screen.lines + 8),
        background,
    )
    draw = ImageDraw.Draw(image)
    for y in range(screen.lines):
        row = screen.buffer[y]
        for x in range(screen.columns):
            cell = row[x]
            char = cell.data or " "
            cell_foreground = _colour(getattr(cell, "fg", "default"), foreground, palette)
            cell_background = _colour(getattr(cell, "bg", "default"), background, palette)
            if getattr(cell, "reverse", False):
                cell_foreground, cell_background = cell_background, cell_foreground
            px, py = 4 + x * cell_width, 4 + y * cell_height
            if cell_background != background:
                draw.rectangle(
                    [px, py, px + cell_width, py + cell_height], fill=cell_background
                )
            if char != " ":
                bold = bool(getattr(cell, "bold", False))
                draw.text(
                    (px, py),
                    char,
                    font=font,
                    fill=cell_foreground,
                    stroke_width=1 if bold else 0,
                    stroke_fill=cell_foreground if bold else None,
                )
                if getattr(cell, "underscore", False):
                    draw.line(
                        [px, py + cell_height - 2, px + cell_width - 1, py + cell_height - 2],
                        fill=cell_foreground,
                    )
                if getattr(cell, "strikethrough", False):
                    draw.line(
                        [px, py + cell_height // 2, px + cell_width - 1, py + cell_height // 2],
                        fill=cell_foreground,
                    )
    if not getattr(screen.cursor, "hidden", False):
        cursor_x, cursor_y = screen.cursor.x, screen.cursor.y
        if 0 <= cursor_x < screen.columns and 0 <= cursor_y < screen.lines:
            px, py = 4 + cursor_x * cell_width, 4 + cursor_y * cell_height
            draw.rectangle(
                [px, py, px + cell_width - 1, py + cell_height - 1],
                outline=cursor_colour,
                width=2,
            )
    image.save(path, format="PNG")


def terminal_snapshot(
    session: str | None = "main",
    output_path: str | None = "",
    wait_ms: int | None = 100,
    context: ToolContext | None = None,
    *,
    renderer=None,
) -> str:
    """Render one live PTY screen to PNG and return it through js vision handling."""
    if context is None:
        return "ERROR: missing ToolContext"
    session = text_or_default(session, "main").strip() or "main"
    state = context.terminal_sessions.get(session)
    if state is None:
        return f"ERROR: no terminal session named {session!r}; use terminal_session first"
    refusal = _jail_refusal(state, session, context)
    if refusal is not None:
        return refusal
    raw_output_path = text_or_default(output_path)
    if raw_output_path and Path(raw_output_path).suffix.lower() != ".png":
        return "ERROR: output_path must end in .png"
    _drain(state, min(int_or_default(wait_ms, 100, minimum=0), 10_000))
    snapshot_n = state["snapshot_n"] + 1
    if raw_output_path:
        target = context.resolve_path(raw_output_path, write=True)
    else:
        safe_session = re.sub(r"[^a-zA-Z0-9_.-]+", "-", session).strip("-") or "main"
        target = paths.terminal_snapshots_dir(context.chat_dir) / f"{safe_session}-{snapshot_n:02d}.png"
    try:
        context.snapshot(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        with state["changed"]:
            state["previous_lines"] = _render_lines(state["screen"])
            (_draw_screen if renderer is None else renderer)(state["screen"], target)
    except Exception as exc:
        return f"ERROR: could not render terminal snapshot: {type(exc).__name__}: {exc}"
    state["snapshot_n"] = snapshot_n
    return fs.fs_read(file_path=str(target), context=context)


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "terminal_session",
            load_description("terminal_session"),
            terminal_session,
            {
                "action": {"type": "string", "enum": ["start", "send", "look", "resize", "stop", "list"]},
                "session": {"type": "string", "default": "main"},
                "command": {"type": "string"},
                "keys": {"type": "string"},
                "text": {"type": "string"},
                "cwd": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 120_000, "default": 700},
                "wait_for": {"type": "string"},
                "cols": {"type": "integer", "minimum": 1, "maximum": 400},
                "rows": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            required=("action",),
            presentation=Presentation(key=("command",), body="command", lexer="bash", kind="command"),
        ),
        Tool(
            "terminal_snapshot",
            load_description("terminal_snapshot"),
            terminal_snapshot,
            {
                "session": {"type": "string", "default": "main"},
                "output_path": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 10_000, "default": 100},
            },
        ),
    )
