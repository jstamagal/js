# Screen, scrollback, status bar, windows

## The application (`screen.build_app`)

`build_app(...)` returns `(Application, window-1 Scrollback)`. It is called
from `Repl.run` with these arguments:
- `prompt=display.prompt`, `history`, `completer`;
- the callbacks `on_line`, `on_interrupt`, `on_eof`, `on_ex`;
- `turn_active=sup.turn_active`, `status=Repl.status`;
- `editing_mode` (read from `EDITING_MODE` on every render);
- `echo=_echoes`;
- `key_bindings`: paste and clipboard image, merged after the screen's own;
- `keymap=state.keymap`, `windows`.

Tests swap parts through the hooks `layout_factory`, `application_factory`,
`complete_tab` and `handler_factory`.

The layout is an `HSplit` inside a `FloatContainer`. Top to bottom:

1. `windows.container(...)`: one pane per visible window. Each pane is a `BufferControl` over that window's read-only `Scrollback.buffer`, with `AnsiLexer` (which turns the ANSI escapes js prints into styles) and `wrap_lines=True`. Each view keeps its own prompt_toolkit `Window`, and so its own scroll position.
2. The status bar: one row, style `class:status`.
3. The input buffer:
   - It wraps, and grows up to half the screen (at least 10 rows) before it scrolls.
   - The prompt mark is on the first row; wrapped rows are indented to the mark's width.
   - In vi mode the buffer is multi-line.
4. The exit-armed hint row (`EXIT_ARMED`), shown only while an exit is armed.
5. The `:` ex line, shown only while it has focus.
6. The search toolbar (Ctrl-R).
7. A float: `MultiColumnCompletionsMenu` at the cursor.

Application flags:
- `full_screen=True` and `mouse_support=False`, so the terminal's own selection works on what is visible, and the wheel does not scroll the scrollback (PageUp/PageDown do).
- `color_depth=DEPTH_24_BIT` always. Without it, `TERM=linux` would snap colours to 16.
- `min_redraw_interval = 1/SCREEN_REDRAWS_MAX`.
- `style=DynamicStyle`: the status style (`COLOR_STATUS_TEXT` on `COLOR_STATUS_BACKGROUND`, bold) and the screen background (`COLOR_BACKGROUND`), re-read on every repaint. Under `NO_COLOR`, the bar is `bold reverse`.

## Getting text onto the screen

`screen.capture_stdio(loop, scrollback, app)` sets `sys.stdout = sys.stderr =
_ScreenStdout` for the life of the app:
- `write(s)` → `loop.call_soon_threadsafe(scrollback.append, s)` → `app.invalidate()`. It is safe from any thread.
- The target is `screen.writing_to.get()` (a ContextVar) or window 1. `screen.writing(scrollback)` aims one context's prints at another window. Subagent tasks run inside it.
- `isatty()` is True, and `fileno()` is the real terminal's.
- `write_folded(folded, whole)` makes a fold that Ctrl-O opens. The kernel panel uses it.

`start_repl` touches `get_app_session().output` *before* stdout becomes the
transcript tee, because prompt_toolkit binds its output to whatever
`sys.stdout` is at first use.

Three adapters queue onto the loop in the same order as plain writes:

| Adapter | Scrollback call | Used for |
|---|---|---|
| `ScreenLive.update` / `commit` | `answer_update` / `answer_commit` | the streamed markdown answer; `width()` = columns − 1, at least 20 |
| `ScreenExchange.open` / `update` / `close` | `exchange_open` / `exchange_update` / `exchange_close` | tool exchanges, redrawn in place |
| `ScreenReasoningDisplay.append` / `answer_started` / `finish` | a `ReasoningBlock` from `scrollback.reasoning(level)` | reasoning |

## Scrollback (`js/screen_scrollback.py`)

`Scrollback` wraps a read-only `Buffer`. Only the loop thread touches it.

- **`append(text)`** buffers text until it holds a newline or 200 characters, then commits it.
  - Variation selectors U+FE0E and U+FE0F are always dropped, and skin-tone modifiers are dropped on `TERM=linux`. prompt_toolkit and the terminal disagree on the width of these characters, which leaves ghost cells after a repaint.
- **Spans** are regions that are re-rendered in place, with offsets kept current as text around them moves. There are two kinds:
  - **`AnswerSpan`**: the live answer, or one tool exchange.
    - An exchange closed with `expanded` stays a span. It shows `text` plus the `TOOL_EXPAND` hint (`{key} to expand`): on the first row when it fits, otherwise on rows of its own.
    - Ctrl-O swaps it to `expanded`.
  - **`ReasoningBlock`**: the original reasoning text, cleaned, word-wrapped to `block_width()` with a wrap cache.
    - At level 1 it collapses to its heading when the answer starts, unless it was toggled by hand (`manual`).
- **`toggle_reasoning()`** (Ctrl-O) opens every reasoning block with text and every folded exchange, or folds them all again when none is folded. It acts on the window on screen only.
- **Trimming.** `_set_text` keeps the last `SCROLLBACK_LINES_MAX` lines plus the extra rows of the spans that are open, so unfolding a block never pushes its own top out.
- **Following the tail.** The buffer follows the end only while the cursor is at the end. After PageUp, new output does not yank you back down. Following resumes once PageDown brings the cursor back to the very end.

## Status bar (`js/status_bar.py`, data from `repl._status_bar_line`)

```
[HH:MM] [win] provider/model ctx      ⠹ phase 1,200      [Act: 3,5] agent/session keepalive cache 87% $0.0123
```

- **Left:** `STATUS_CLOCK` (drawn in `COLOR_STATUS_ACCENT`), then `STATUS_WINDOW` while more than one window is open, then `STATUS_ROUTE` and `STATUS_CONTEXT` (context tokens).
- **Centre**, only while a turn runs: `STATUS_SPINNER` (`SPINNER_FRAMES`), `STATUS_PHASE`, `STATUS_REPLY` (output tokens, in hundreds, then one-decimal k from 10k). The phase is chosen by `turn_centre`, first match wins:
  1. a retry wait;
  2. a running tool and its elapsed time;
  3. compacting;
  4. a first-byte wait longer than 1 s;
  5. otherwise, the output-token count.
- **Right:** `STATUS_ACTIVITY` `[Act: …]` (hidden windows with unseen output), `STATUS_WHO` agent/session, `STATUS_KEEPALIVE` (the next idle cache refresh), `STATUS_CACHE`, `STATUS_COST`.
- **When it does not fit,** these steps run in order until it fits:
  1. drop the keepalive;
  2. drop the cache field;
  3. cut the model to its last 12 characters;
  4. drop the provider;
  5. drop the output count;
  6. drop the cost;
  7. drop the agent.

  If it still does not fit, the session name is elided, then the left group is cut.
- **In a subagent's window,** the bar shows that subagent's model, agent, session, context and busy state.
- **Repaint rate:** `status_bar.tick` invalidates every 0.1 s while a turn or subagent runs, else every 1 s.

Every field is a `/fset` format (`STATUS_*` in `js/messages.py`), so its text and colours can be changed without touching code.

## Windows (`screen.Windows`, ircII-style)

- **Window 1** is the main conversation. It always exists and cannot be killed or renumbered.
- **Opening.** `open()` numbers a new window with the lowest free number from 2, up to `WINDOW_MAX` (9) open at once. A new window starts hidden.
- **On screen and current.** `visible` lists the windows on screen, top to bottom; the others keep running. `current` is the visible window that typed lines, scroll keys, Ctrl-O and the status bar act on. `previous` is used by `back`.
- **Activity.** Output to a hidden window marks it `active`, and it shows in `[Act: …]` until you view it.
- **Splitting the screen.** With several windows visible, each pane gets a label row (`[N*] name agent state`) under it, if there are enough rows. With fewer than visible + 3 rows, only the current window shows.

### `/window` ops (`js/repl_window_commands.py`)

`/window op [arg] op [arg] …` runs its ops in order, and the first refusal stops
the rest. Bare `/window` is `list`. An op may be shortened to a prefix that names
one op, or names one op that every other match starts with. A bare number or
window name means `refnum`.

| Op | Arg | What it does |
|---|---|---|
| `list` | | one row per window: number, `*` current / active mark, name, agent, state (`running`/`new`/`finished`), visible |
| `new` | | open a window on screen under the current one; its first typed line launches the current agent as a subagent there |
| `agent` | agent | the current window's next line starts a new conversation with that agent (not window 1, not while busy) |
| `kill` | | stop what runs in the current window and close it (window 1 refuses) |
| `kill_others` | | kill every window except 1 and the current |
| `hide` / `hide_others` | | take the current window off screen / leave only it |
| `show` | window | put it on screen under the current one and make it current |
| `swap` | window | trade places with it |
| `refnum` | window | make it current; a hidden one takes the current one's place |
| `goto` | n | the nth window on screen, from the top |
| `next` / `previous` / `back` | | cycle by number / the previously current window |
| `name` | name or `-` | name the window (`-` clears it; digits refused; unique) |
| `number` | n | renumber the current window, trading numbers |
| `move` | n | move the current window n rows of windows down (up when negative) |
| `grow` / `shrink` / `size` | n | change or set its rows |
| `balance` | | share rows evenly |

There is no `close` op. The op is `kill`. Window ops run on the loop through
`repl_job_commands._on_loop`. Keys: `c-w 1`…`9`, `c-w n` `p` `b` `h` `k`.

### Subagent windows (`js/subagent_windows.py`)

- **What gets a window.** In the REPL, `subagents.window_opener` is set to `SubagentWindows.open`, so every subagent a `task` call launches gets a hidden window (if one is free). The child's telemetry draws its answer, reasoning and tool exchanges there, through the same `ScreenLive` / `ScreenExchange` / `ScreenReasoningDisplay` adapters, and its prints land there (`writing`).
- **Typing in a subagent's window:**
  - While it runs, the line is queued in `inbox` and delivered at its next tool boundary (`steer`).
  - After it finishes, the line runs a new turn on the subagent's own session, with its agent, model, effort and tools. The parent is not told.
  - A table command typed there runs as anywhere, with its output in that window.
- **Ctrl-C in a subagent's window** cancels that subagent and drops its inbox. It does not touch the main turn.
- **Closing.** A window that was never on screen closes when its task ends, unless `WINDOW_KEEP_UNSEEN` is on.
- **No free window.** When `WINDOW_MAX` windows are open, the subagent runs with no window.

Not built: binding a window to an event source, or a window per model/provider
(the design in `docs/nonblocking-windows.md`). Every window is either window 1
or a subagent window.

## Pickers

- **`/model`, `/pick-model`:** `js/picker.py`, a prompt_toolkit picker over saved logins and their cached model lists.
- **`/session` and a bare `js --session`:** `js/session_picker.py`. It lists sessions, `/` searches, and `b` browses messages. The list data comes from `js/session_query.py` and `js/session_index.py`.
- **`/skills`:** `js/skill_picker.py`, which toggles skills and writes `SKILLS_DISABLED`.
- **`js/curses_menu.py`** is the login screens' curses widgets. The REPL does not use it.

## Startup banner and resume

- **The banner** (`repl._default_startup_banner`) is printed into the scrollback when `run` starts: the MOTD (`motd.pick(MOTD_FILE, MOTD_DIR)`), `STARTUP_TITLE`, agent, model, prompt dirs, session file, the isolation line, a hint, notices (resumed, prompt changed, empty session), then the rc and keybinding errors. A `ReplAssembly.banner` replaces it.
- **Resume.** `_show_resume` then redraws the last `RESUME_EXCHANGES` exchanges with the screen's exchange factory, so the replayed tool rows fold and unfold like live ones.
- **Leaving.** On exit, `print_resume_hint` prints the `js … --session …` command that reopens the chat.
