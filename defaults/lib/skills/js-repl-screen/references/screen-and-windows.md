# Screen, scrollback, status bar, windows

## The application (`screen.build_app`)

`build_app(...)` returns `(Application, window-1 Scrollback)`. It is called
from `Repl.run` with these arguments:
- `prompt=display.prompt`, `history`, `completer`;
- the callbacks `on_line`, `on_interrupt`, `on_idle_interrupt`, `on_rewind`, `on_eof`, `on_ex`;
- `turn_active` (`Repl._running`: the window on screen runs a turn or a slow command), `status=Repl.status`, `topbar=Repl.topbar`;
- `editing_mode` (`EDITING_MODE`);
- `echo`: whether a line shows in the scrollback (`_echoes`; nothing once the session ends);
- `key_bindings`: paste and clipboard image, merged after the screen's own;
- `keymap=state.keymap`, `windows`, `agents` (the agents pane), `board` (the board panel).

A sent line is echoed and handed to `on_line` as its Enter is read, before the keys after it.

Tests swap parts through the hooks `application_factory` and
`handler_factory`.

The layout is an `HSplit` inside a `FloatContainer`. Top to bottom:

0. The top bar, then the board panel (`screen._board_panel`, `js/board_panel.py`), only while it has a row to show: see "Top bar" and "The board panel" below.
1. `windows.container(...)`: one pane per visible window. Each is a `ScrollbackWindow` over that window's `Scrollback`, kept by its view. It lays out only the lines on screen, keeps their rows while they are, and writes the same row objects into the next frame, which the comparison with the last frame then skips (`frame._write_changed_rows`, in place of prompt_toolkit's). The bars, the labels and the panes keep their rows the same way (`frame.Text`, `frame.Lines`). A row is a `screen_scrollback.Row`, never changed once laid out: draw over a copy.
2. The agents pane while it is open, then the status bar: one row, style `class:status`.
3. The input buffer:
   - It wraps, and grows up to half the screen (at least 10 rows) before it scrolls.
   - The prompt mark is on the first row; wrapped rows are indented to the mark's width.
   - In vi mode the buffer is multi-line.
4. The hint row (`Windows.hint`), shown for `EXIT_ARM_TIMEOUT` seconds or until a line is sent: what a second press does (`EXIT_ARMED`, `CLEAR_ARMED`), and `TURN_STILL_STOPPING` when a stopped turn waits for a tool nothing can interrupt. It is there however far up the window is scrolled.
5. The `:` ex line, shown only while it has focus.
6. The search toolbar (Ctrl-R).
7. A float: `MultiColumnCompletionsMenu` at the cursor.

Application flags:
- `full_screen=True` and `mouse_support=True`: `js.mouse` takes the mouse's events (see [The mouse](#the-mouse-jsmousepy)); prompt_toolkit turns the reporting off on exit, on suspend and while a program has the terminal; `Mouse.give_back` does for a stuck js that is killed.
- `color_depth=DEPTH_24_BIT` always. Without it, `TERM=linux` would snap colours to 16.
- `min_redraw_interval = 1/SCREEN_REDRAWS_MAX`: it paces text that arrives. A key gets its frame at once, and for 30 ms after one no frame is held back (`KEY_CAUSES_S`).
- `style=DynamicStyle`: the status style (`COLOR_STATUS_TEXT` on `COLOR_STATUS_BACKGROUND`, bold); the screen background is `COLOR_BACKGROUND`. Under `NO_COLOR`, the bar is `bold reverse`.

**What a frame reads.** The bars, the prompt, the labels, the panes, the styles and the settings of the frame are texts wrapped in `_watched`, and a frame draws them as last read. `_before_render` has them read again for a frame that something other than the input line asked for (`windows.invalidate`, a change of focus, a clean screen). A letter typed and a running turn's output do not: the tick reads them ten times a second while a turn runs and else once a second (`_refresh`), and asks for a frame when one reads otherwise. So whatever changes what a bar shows calls `windows.invalidate`, not `app.invalidate`.

## Getting text onto the screen

Each window has one `screen.Pane` (`View.pane`, made by `Windows.attach`), and
everything drawn in the window goes through it. A turn is handed its pane as
`Telemetry.pane`. Each call may come from any thread: it is queued on the loop,
in order, and asks for no redraw. The scrollback's window does that when it is
on screen (`Scrollback.changed`, `Windows`), so output to a hidden window costs
no redraw.

| `Pane` | Block in the scrollback | Used for |
|---|---|---|
| `print(text)`, `flush()` | appended text | anything printed |
| `reply(markdown)` | a `Reply` (with Markdown on), else appended text | the streamed answer, as a `display.Display`; `width()` = columns − 1, at least 20 |
| `reasoning()` | a `ReasoningBlock`: `append` / `answer_started` / `finish` | reasoning |
| `exchange()` | an `Exchange`: `update` / `close` | tool exchanges, redrawn in place |
| `folded(folded, whole)` | an `Exchange` that is closed already | the kernel panel, unfolded with Ctrl-O |

**An open reply is the last block.** Whatever else is drawn while it streams
(a command's output, the echo of a line, a subagent's line) goes above it, so
nothing splits an answer. The rule is `Scrollback._end`, and nowhere else.

`screen.capture_stdio(pane)` sets `sys.stdout = sys.stderr = _ScreenStdout` for
the life of the app, for what is printed without a pane in hand:
- `write(s)` → `pane.print(s)`, on the pane in `screen.writing_to` (a ContextVar) or window 1's. `screen.writing(pane)` aims one context's prints at a window. Subagent tasks run inside it.
- `isatty()` is True, and `fileno()` is the real terminal's.

## Scrollback (`js/screen_scrollback.py`)

`Scrollback` is a list of blocks (`_Block`): runs of appended text, answers (`Reply`) and the spans redrawn in place. For each block it keeps how many newlines the blocks up to it hold, so `line(n)` finds a row by bisection, and a change costs work in the size of the block that changed, however long the chat is: no whole text is joined, split or copied. `text`, `line_count`, `cursor_row()`, `scroll(rows)` and `following()` are what readers use; `clear()` drops every block. Only the loop thread touches it.

- **`append(text)`** buffers text until it holds a newline or 200 characters, then commits it.
  - Variation selectors U+FE0E and U+FE0F are always dropped, and skin-tone modifiers are dropped on `TERM=linux`. prompt_toolkit and the terminal disagree on the width of these characters, which leaves ghost cells after a repaint.
- **Spans** are blocks that are re-rendered in place; a redraw changes the row counts from that block on and nothing before it. There are two kinds:
  - **`Exchange`**: the row of a run of tool calls, one call drawn whole, or an answer that reasoning came before.
    - One closed with `expanded` stays a span. The marked span shows a hint after its first row where it fits: `FOLD_HINT_EXPAND` (`▸ {key} to expand`), on an answer `FOLD_HINT_REASONING`.
    - Ctrl-O swaps the marked span to `expanded`.
  - **`ReasoningBlock`**: the reasoning as it streams while DEBUG is on, cleaned, word-wrapped to `block_width()` with a wrap cache; it folds to its heading.
- **The fold mark.** One block that folds is `marked`. `mark_on_screen` puts the mark on the block that folds whose first row is lowest among those on screen, unless the fold keys placed it and a row of that block is still there; `step_mark` (Alt-Up / Alt-Down) moves it.
- **`toggle(block)`** (Ctrl-O, `fold_toggle`, on the block `fold_target` returns: the marked one) unfolds that one block, or folds it when it is open. **`toggle_all()`** (Alt-O, `fold_all`) unfolds every block that folds, or folds them all again when none is folded; whole forms not drawn yet unfold from the newest back, `UNFOLD_S` of the loop at a time. The keys act on the current window only.
- **Trimming.** `_trim` keeps the last `SCROLLBACK_LINES_MAX` lines (`lines_max` for one scrollback: 0 or less keeps every line, as the `/demo` window's does) plus the extra rows of the spans that are open, so unfolding a block never pushes its own top out. A span still replaceable is dropped whole or kept whole; other blocks are cut at a line.
- **Following the tail.** The cursor is a block and a line of it (`_anchor`), or none while it follows the tail. At the tail the view follows everything that arrives, whoever started the turn. After PageUp nothing moves it until PageDown brings the cursor back to the very end or a line is sent (`line_sent`); `below` says output landed under it meanwhile, and `Windows.below` puts `STATUS_BELOW` (`▼ new output below · PgDn`) on the status bar while the last line is off screen.
- **A fold at the tail** keeps the block on its row (`hold`) until the next output (`_arriving`); a span redrawn on the rows it has, such as a running command's clock, is no output.
- **What js does by itself prints nothing.** A chat title, a cache refresh, an idle compaction, the observer and a subagent without a window run under `output.Unattended`; a wake, a finished worker and a changed settings file have no line. What failed and the owner must know of does.
- **`Reply`** is an answer as it streams: `commit` finishes text, `update` redraws the part after it, `end` lets later text follow it. Above an open one only whole lines are shown; one not yet ended waits.

## The mouse (`js/mouse.py`)

- **Where events go.** `Mouse.take` takes them out of what `key_processor.feed_multiple` is given, so none is a key: `Ctrl-W`, a wheel notch, `2` is still `Ctrl-W 2`. `report_drags` asks for presses, the wheel and moves with a button held (`?1002h`), not every move.
- **The wheel** moves the window under the pointer `WHEEL_ROWS` rows (`Windows.turn`, `ScrollbackWindow.turn`), the current one over anything that does not scroll; over the agents pane it moves the pane's row (`KeysPane.wheel`), over the completions their columns. `ScrollbackWindow.skip` is how many rows of the top line are above the window, so a line taller than it scrolls too. The pickers do not take the mouse: the terminal sends them the wheel as arrow keys.
- **A selection** is held as places in the scrollback (block, line, cell), so it stays on its text while output arrives or the wheel turns. `ScrollbackWindow.over` draws it. Letting go copies; the next key or press clears it. Two clicks select a word, three a line. Shift leaves the drag to the terminal. The middle button pastes.
- **What a copy holds** (`js/copy_rows.py`): a renderer that draws a margin, a mark, a frame or a line break puts a mark of no width there (`LINE`, `WRAP`, `SPLIT`, `DRAWN`), which `marked` turns into an escape that draws nothing; `text_of` reads them back. A new renderer that wraps or frames text needs them, or its copy has the frame in it.
- **The clipboard** (`js/clipboard.py`): `COPY_COMMAND`, else `wl-copy` or `xclip`, else the terminal (OSC 52).

## Top bar (`status_bar.topbar_format`, `Repl.topbar`)

One row above the scrollback, drawn by `screen.build_app(topbar=...)` in the
status bar's style (`class:status`, so a theme recolours both). Its format is the
/fset entry `TOPBAR_FORMAT`, the same %-codes as the status bar plus `%T` (the
chat's `/name` title, `repl._top_title` from `session_text.title_shown`, which
never waits for a thread that is reading the chat) and `%D` (the working directory, `~`-shortened, the first field to give
way). Stock: `%{*COLOR_STATUS_ACCENT}js%C — %T%|%D`. `TOPBAR_FORMAT none` hides
the row. The title usually comes from `js/chat_title.py`: after a saved turn the
REPL calls `chat_title.after_turn`, which asks the `tiny` model role
(`js/model_roles.py`, setting `MODEL_ROLES`) for a title with T3 Code's prompts
when `AUTO_TITLE` is on and the chat has none; `/name auto` reruns it. The role
has a main model and fallbacks (`gpt-luna >= 6`, `provider/model`), and `ask` goes
on to the next when one fails; with `tiny` and `smol` unset nothing is asked. When none
answers, the bar shows `TOPBAR_NO_TITLE` (`no title: sonnet-5-6 and 6 more failed`)
until a title arrives; the next turn tries again, and `/name auto` prints the reason.
`AUTO_TITLE_CHECK` N has it look every N messages of the user's whether a title
js wrote (`"auto": true` in the record) still fits (`check_due`, `check_prompt`).

## Status bar (`js/status_bar.py`, data from `Repl.status`)

The bar is drawn in the /fset entry `STATUS_FORMAT` (`status_bar.status_format`,
`parse_format`, `render_group`), js's own %-codes. Its stock value,
`%c %n %r %x%=%b %d %o%|%v %a %w %u %h %$ %t` (`DEFAULT_FORMAT`, `defaults/etc/fset`), is
the bar below; `tests/test_status_format.py` holds the bar's code from before
the format and checks the default draws the same text. A code with nothing to
show takes the spaces before it with it (after it at a group's start); an
unknown code is its text; colour codes work as in any format and colour the
codes' text too. `status_line` puts the clock in `COLOR_STATUS_ACCENT`, wherever
`%c` is. `/help fset STATUS_FORMAT` lists
the codes.

| Code | Shows | Format it is drawn through |
|---|---|---|
| `%c` | the clock, `[HH:MM]`, in `COLOR_STATUS_ACCENT` | `STATUS_CLOCK` |
| `%n` | the window on screen, `[2]`, while more than one is open | `STATUS_WINDOW` |
| `%r` | the route, `provider/model` | `STATUS_ROUTE` |
| `%p` | the provider | none |
| `%m` | the model | none |
| `%x` | the context, `ctx 48,213` | `STATUS_CONTEXT` |
| `%b` | the spinner, while a turn runs | `STATUS_SPINNER` |
| `%d` | what the turn is doing: a tool and its seconds, `compacting`, a retry's wait | `STATUS_PHASE` |
| `%o` | the output count, `out 1,200`, while a turn runs | `STATUS_REPLY` |
| `%v` | the new-output-below mark | `STATUS_BELOW` |
| `%a` | windows with output not seen, `[Act: 3,5]` | `STATUS_ACTIVITY` |
| `%w` | `agent/session` | `STATUS_WHO` |
| `%g` | the agent | none |
| `%s` | the session | none |
| `%u` | the cache keepalive's next refresh, `warm 14:05` | `STATUS_KEEPALIVE` |
| `%h` | the prompt cache hit, `cache 87%` | `STATUS_CACHE` |
| `%$` | the session's cost | `STATUS_COST` |
| `%t` | what is left of `--cap` | `STATUS_CAP` |
| `%e` | the reasoning effort the next turn asks for, `effort high` | `STATUS_EFFORT` |
| `%k` | the editing mode, `emacs` or `vi` | `STATUS_EDITING` |
| `%=` | the centred group starts here | |
| `%\|` | the right-aligned group starts here | |
| `%%` | a `%` | |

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
- **Right:** `STATUS_BELOW` while output landed under a scrolled-up view (it never gives way), `STATUS_ACTIVITY` `[Act: …]` (hidden windows with unseen output), `STATUS_WHO` agent/session, `STATUS_KEEPALIVE` (the next idle cache refresh), `STATUS_CACHE`, `STATUS_COST`, then `STATUS_CAP` (what is left of `--cap`, only with it; it does not give way).
- **When it does not fit,** these steps run in order until it fits:
  1. drop the keepalive;
  2. cut the activity list to its first 3 runs of numbers;
  3. drop the cache field;
  4. cut the model to its last 12 characters;
  5. drop the provider;
  6. drop the output count;
  7. drop the cost;
  8. drop the agent.

  If it still does not fit, the session name is elided, then the left group is cut.
- **In a subagent's window,** the bar shows that subagent's model, agent, session, context and busy state.
- **Repaint rate:** `status_bar.tick` looks every 0.1 s while the window on screen runs a turn, else every 1 s, and repaints only when a line reads otherwise (`Windows.refresh`).

Every field is a `/fset` format (`STATUS_*` in `js/messages.py`), so its text and colours can be changed without touching code.

## Windows (`screen.Windows`, ircII-style)

- **Window 1** is the main conversation. It always exists and cannot be killed or renumbered.
- **Opening.** `open()` numbers a new window with the lowest free number from 2, up to `WINDOW_MAX` (100) open at once. A new window starts hidden. When every window is open, `SubagentWindows.reclaim` closes the first `closable` one (ended, off screen, not named; those with nothing unseen first).
- **On screen and current.** `visible` lists the windows on screen, top to bottom; the others keep running. `current` is the visible window that typed lines, scroll keys, Ctrl-O and the status bar act on. `previous` is used by `back`.
- **Activity.** Output to a hidden window marks it `active`, and it shows in `[Act: …]` until you view it.
- **Splitting the screen.** With several windows visible, each pane gets a label row (`WINDOW_LABEL`: `[N*] who  state  doing  task`, who being the run's handle and path as its subagent lines name it, with the window of whoever started it when that is not window 1) under it, if there are enough rows. With fewer than visible + 3 rows, those of the board panel and the agents pane not counted, only the current window shows.
- **Output to a hidden window costs no redraw**; a window on screen asks for its own (`Scrollback.changed`, `on_screen`). A subagent line written while a reply streams in its window waits for the reply to end (`Scrollback.notice`).

### `/window` ops (`js/repl_window_commands.py`)

`/window op [arg] op [arg] …` runs its ops in order, and the first refusal stops
the rest. Bare `/window` is `list`. An op is its whole word, in any case. A bare number or
window name means `refnum`.

| Op | Arg | What it does |
|---|---|---|
| `list` | | a heading with the counts, then one row per window as the tree of who started whom: number, `*` current / `+` active mark, who, state (`idle`, `running 1m14s`, `new: ...`, `finished after ...`, `failed after ...`, `cancelled after ...`), on screen, what it is doing (its tool or its wait, the lines queued for it) and its task; then how many closed windows are kept |
| `new` | | open a window on screen under the current one; its first typed line launches the current agent as a subagent there |
| `agent` | agent | the chat in the current window goes on with that agent, on the model and effort it has, refused while a turn runs in it; in an empty window the next line starts a conversation with it. Window 1: `repl_agent_commands.go_on_as`; a subagent's: `SubagentWindow.set_agent` |
| `model` | optional model | show the current chat's model or switch it for its first or next turn; `/window N model MODEL` selects window N first |
| `kill` | | stop what runs in the current window and close it (window 1 refuses) |
| `kill_others` | | kill every window except 1 and the current |
| `kill_finished` | | close every window whose agent has ended, now |
| `closed` | | the closed windows kept, newest first, and where each agent's session is |
| `reopen` | n or name | open a closed window again, its output and conversation with it |
| `up` | | the window of the agent that started this one |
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
| `keys` | | every window key as the keymap binds it, then every op |
| `help` | [op] | every op, one line each; with an op, its argument and an example |

There is no `close` op. The op is `kill`. Window ops run on the loop. Keys: `c-w 1`…`9`, `c-w n` `p` `b` `+` (next window with output not seen) `u` (up) `g` (`/window` on the input line) `l` (list) `?` (keys) `h` `k`, and `c-w a` for the agents pane. `/agent` bare names the agent of the window you are in; `/agent NAME` is the `agent` op on it.

### Subagent windows (`js/subagent_windows.py`)

- **What gets a window.** In the REPL, `subagents.window_opener` is set to `SubagentWindows.open`, so every subagent a `task` call launches gets a hidden window (if one is free). The child's telemetry has that window's `Pane`, so its answer, reasoning and tool exchanges are drawn there, and its prints land there (`writing`).
- **Typing in a subagent's window:**
  - While it runs, the line is queued in `inbox` and delivered at its next tool boundary (`steer`), which ends what its tool waits on early (`StopScope.wake`).
  - After it finishes, the line runs it again on its own session, with its agent, model, effort and tools (`subagents.start_typed`): a job of the task tree with a handle of its own, held to `SUBAGENT_WORKERS_MAX`. The parent is not told.
  - A chat has one window: when somebody else goes on with it (`send`), that run shows in the same window, opened again if it was closed. A line typed while that run waits for its slot goes to it.
  - `/set EFFORT` typed there also sets the effort of its conversation (`set_effort`), as `/model` there sets its model.
  - A table command typed there runs as anywhere, with its output in that window.
- **Ctrl-C in a subagent's window** stops that subagent and shows window 1; Esc stops it and stays, and with nothing running shows window 1. The lines that waited in its inbox go with the next line typed there (`SubagentWindow.held`). A line whose run had not started goes back to the input line. A run stopped another way (`/agents stop`, a `task` kill) gives back the lines it never got to; while another window is the current one they wait in its window (`unsent`). Neither key touches the main turn. Closing the window gives its lines back to the input line.
- **Closing.** A window closes by itself once its agent has finished, failed or been cancelled, as `WINDOW_CLOSE` says: `ended` (default) at once when off screen, or when you leave it; `seen` once its output has been on screen too; `never` only by `kill` or `kill_finished`. A named window stays. A closed window that had a conversation is kept for `/window closed` and `reopen`.
- **No free window.** When `WINDOW_MAX` windows are open and none can be reclaimed, the subagent runs with no window; only the first of a fan-out to find none says so.
- **A window that runs no agent.** `screen.View.owner` may be another kind of owner: the `/demo` window (`js.demo.DemoWindow`). It names itself on the list (`who`, `state`), counts as no agent, and `/window agent` refuses it.

### The board panel (`js/board_panel.py`)

Pinned at the top of the screen, over every window: the newest note of each
of the main agent's subagents, one row a subagent in the order they started,
each `BOARD_PANEL_LINE` (sender handle, kind, first line of the body), cut to
the width with `…`. A row goes once its subagent has ended and the main agent
has its result (`task_jobs.result_due`). A message counts when it was delivered to `main` (posts,
asks, observer flags) or is a worker's `result` line (`board.ended`,
telemetry posted when a worker's run ends). `board.Received` reads the
room's `log.jsonl` as it grows (a line logged undelivered carries
`"delivered": false`), never the inbox, so the model gets every message as
before. `board_panel.tick` polls every `swarm.POLL_S` and invalidates when
one came.

- Rows: `BOARD_LINES_MAX` (`/set`, default 4, 0 hides it), at most a quarter of the screen: the subagents heard from last.
- Colours: `COLOR_BOARD_TEXT` (white) on `COLOR_BOARD_BACKGROUND` (teal) (`status_bar.board_style`). An empty background is `status_bar.band_background`: a hair off `COLOR_BACKGROUND`, else off the background the terminal reported (`js/terminal_background.py`, OSC 11 asked once before the screen starts, a real terminal only), else `#1c1c24` / `#ebebef`. The agents pane's empty `COLOR_PANE_BG` takes the same path.

### The agents pane (`js/agents_view.py`, `/agents`, Ctrl-W a)

A pane above the status bar, half the screen at most (all but four rows while
the `?` help or the selected row opened needs more), that stays up while you
type: every subagent the main agent's tasks started, at every depth, one row
each, from the same tree the `task` tool reports (`task_jobs`,
`task_tree.activity`). It reads as a window: a `── agents ──` title rule across
its top, every row of it on `COLOR_PANE_BG`, and no keys row inside it. Rows
are grouped by the state of the main agent's own subagents (needs you,
running, finished), each one's subagents nested under it; a row has its state
mark, label, last text, and on the right its name (handle and run path),
model, tokens and age; where that leaves the label under `LABEL_CELLS` (24),
the right side drops its tokens, then its model. An opened row lists, one a line under it, each after
its label: task, tools, latest (its last text drawn as Markdown, wrapped, four
rows at most), below, inbox, board (its latest lines there), session (from
the js home) and window. `window:
N` shows only while the window is open, so o can show it; a finished
agent's window closes by itself (`WINDOW_CLOSE`), and then the row and o both
say `/window reopen HANDLE` opens it again.

Bare `/agents` and Ctrl-W a give the pane the focus; it keeps it once the
command is done (`screen.KeysPane.asked`, re-applied after `on_line`) until
esc, q or Ctrl-W a. While it has the focus the status bar is replaced by its
keys, `AGENTS: ↑↓ move · enter fold · o window · m message · p pause · x stop
· n new · esc input · q close · ? keys`, built from the same table that binds
them (`screen._agents_pane`, `screen.pane_keys`); the normal bar comes back
when the focus leaves. Another focusable pane gets the same by adding a
`screen.KeysPane` to `build_app`'s ``panes``. k/j move too, m puts `/agents
send HANDLE ` on the input line, p pauses or resumes it and what is beneath
it, x twice stops them (any other key between the two calls the stop off; x
on an agent that has ended says so), n puts `/agents new ` on the input line,
? shows the long keys list in the pane (`agents_view.help_lines`, wrapped under
its text column, never cut). Every action is also an `/agents` command, by
handle.

A window is the original conversation, a subagent chat or a demo. Each chat
can select an independent model. `/set MODEL` remains main/default and does
not change existing workers.

## Pickers

- **Bare `/model`, in any window:** `js/picker.py`, a prompt_toolkit picker over saved logins and their cached model lists; it applies its choice to the focused chat.
- **`/session`, `js session search` and a bare `js --session`:** `js/session_picker.py`. It lists sessions, `/` searches, and `b` browses messages. The list data comes from `js/session_index.py`.
- **Bare `/skill`:** `js/skill_picker.py`, which toggles skills and writes `SKILLS_DISABLED`.
- **`js --login`** is its own full-screen prompt_toolkit app outside the REPL: `js/login_tui.py` (the screen, Keys and Roles), `js/login_tui_providers.py`, `js/login_tui_settings.py`, `js/login_tui_models.py`, drawn with `js/login_tui_kit.py`. The REPL does not use it.

## Startup banner and resume

- **The banner** (`repl._startup_banner`) is printed into the scrollback when `run` starts: the MOTD (`motd.pick(MOTD_FILE, MOTD_DIR)`), `STARTUP_TITLE` (model, agent, `/help`), the isolation line, notices (resumed, prompt changed, empty session), then the rc and keybinding errors.
- **Resume.** `_show_resume` then redraws the last `RESUME_EXCHANGES` exchanges by sending the events a turn sends, so what folds unfolds like in a live one.
- **Leaving.** On exit, `print_resume_hint` prints the `js … --session …` command that reopens the chat.
