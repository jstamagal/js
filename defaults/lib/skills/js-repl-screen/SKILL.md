---
name: js-repl-screen
description: js terminal REPL: slash commands (`/set`, `/model`, `/fset`, `/window`), key bindings, steering and ^C, paste and input, subagent windows, scrollback and folding, the status bar, themes, how tool output and reasoning render, and REPL tests with tests/repl_driver.py. Load when anything looks wrong on screen or a slash command or key misbehaves.
paths:
  - js/{repl*,screen*,frame,status_bar,board_panel,terminal_background,display,rich_text,pieces,code_colours,console,keys,replcomplete,control_sequences,text_layout,tool_display,reasoning_display,usage_display,network_display,login_tui*,picker,exline,subagent_windows,fset,motd}.py
  - defaults/etc/themes
  - defaults/etc/fset
  - tests/repl_driver.py
---

# js REPL and screen

The REPL is one prompt_toolkit full-screen `Application` running on one asyncio
loop. That loop also runs the main turn and every subagent. There is one REPL.
Everything below comes from the code. Where `docs/` disagrees, the code is
right.

Detail lives in four reference files next to this one:

| File | Read it for |
|---|---|
| `references/commands-and-keys.md` | every slash command with its file, markdown commands, aliases, Tab completion, key bindings, the keybindings file, the vi `:` ex line, paste and image handling |
| `references/rendering-and-themes.md` | the path from a stream event to the terminal, tool, reasoning and usage rendering, every display setting, the `/fset` format, themes and colours |
| `references/screen-and-windows.md` | the screen layout, scrollback spans and folding, the status bar, `Windows` and subagent windows, the `/window` ops |
| `references/testing.md` | `tests/repl_driver.py`, a test that passes as written, driving a real REPL in a pty, what a chat keeps |

Two runnable files sit in `examples/`. `examples/repl_turn_example.py` is an end-to-end REPL test you can copy into `tests/`. `examples/drive_repl_pty.py` drives a real `js` REPL in a pty against a recorded stream.

## The shape in one screen

```
start_repl (js/repl.py)                    once per process
  run_opening.open_run                     -> cfg, settled run, messages, notices
  keys.load(keys_file)                     -> keymap (read ONCE)
  live_state(...)                          -> ReplState (js/repl_state.py)
  repl_commands.run_rc_commands            -> jsrc lines replayed as commands
  Repl(...).run() under owning_loop
    screen.build_app(...)                  -> Application + window 1 Scrollback
    telemetry.pane = window 1's Pane       -> the turn draws into the scrollback
    screen.capture_stdio                   -> sys.stdout/stderr = the scrollback
    Turns (state.turns)                    -> the sent lines that wait, run in order
    status_bar.tick task                   -> looks 10x/s busy, 1x/s idle, and
                                              repaints when a bar reads otherwise
  print_resume_hint; maybe exec_session (/sessions search, /new re-exec js)
```

The screen has these regions, top to bottom (`screen.build_app`):
the top bar (1 row, `/fset TOPBAR_FORMAT`) → the board panel (each of the main agent's subagents' newest note, only
while there is one; `js/board_panel.py`) → scrollback windows (one or more `Windows` panes) →
the agents pane (only while open; `js/agents_view.py`) → status bar (1 row) →
input buffer (wraps, grows to half the screen) → exit-armed hint (only while
armed) → `:` ex line (vi, only while focused) → search toolbar. A
`MultiColumnCompletionsMenu` floats at the cursor. `full_screen=True`,
`mouse_support=True` (`js/mouse.py`), `ColorDepth.DEPTH_24_BIT` always.

## Who owns what

| Part | Module | Key names |
|---|---|---|
| Startup, input loop, queue, steering, status-bar data, resume replay | `js/repl.py` | `start_repl`, `Repl.run`, `Repl._on_line`, `Turns.send`, `Turns.advance`, `Turns.run_turn`, `Repl.status`, `Repl._show_resume` |
| Live session state | `js/repl_state.py` | `ReplState.config_for_turn`, `QUIT_WORDS` |
| The command table, the shell's too | `js/commands.py` | `COMMANDS`, `Command` |
| Dispatch, `/help` `/load` `/alias`, jsrc replay | `js/repl_commands.py` | `handle_command`, `run_command` |
| The other commands, by area | `js/repl_{agent,hook,job,model,session,settings,window,workspace}_commands.py` | `_cmd_NAME` |
| A shell command typed in the REPL | `js/repl_shell_commands.py` | `run`: `js NAME ...` in a child, a `command` job |
| `/set` `/fset` `/on` back ends | `js/setcmd.py` | `set_command`, `fset_command`, `on_command` |
| Markdown commands (`etc/commands/*.md`) | `js/prompt_commands.py` | `discover`, `expand` |
| Layout, key handlers, `Windows`, each window's `Pane`, stdout capture | `js/screen.py` | `build_app`, `bind_actions`, `Windows`, `Pane`, `_ScreenStdout` |
| Finding a key's bindings; writing only the rows of a frame that changed | `js/frame.py` | `Bindings`, `Stack`, `Text`, `Lines`, `_write_changed_rows` |
| Scrollback blocks, replaceable spans, folding, trimming, drawing only the rows on screen | `js/screen_scrollback.py` | `Scrollback`, `ScrollbackWindow`, `Reply`, `Exchange`, `ReasoningBlock` |
| The wheel, selecting and copying with the mouse | `js/mouse.py`, `js/copy_rows.py`, `js/clipboard.py` | `Mouse`, `marked`, `text_of`, `copy` |
| Status bar text and style | `js/status_bar.py` | `status_line`, `turn_centre`, `tick` |
| Subagent windows | `js/subagent_windows.py` | `SubagentWindows`, `SubagentWindow` |
| Key actions, default keymap, keybindings file | `js/keys.py` | `ACTIONS`, `default_keymap`, `load`, `keys_file` |
| Tab completion | `js/replcomplete.py` | `JsCompleter.candidates` |
| Parts of the input line: `[paste #N …]`, `[image #N]` | `js/pastes.py` | `insert`, `parts`, `expand`, `shown`, `PartLabels` |
| Clipboard image key | `js/clipimage.py` | `key_bindings`, `read_image` |
| vi `:` ex line | `js/exline.py` | `run_ex`, `EX_COMMANDS` |
| Output event shape and sinks | `js/output.py` | `OutputEvent`, `emit`, `sink_of` |
| Draws events (answer, reasoning, tools, stats) | `js/console.py` | `ConsoleSink`, `ToolTrace` |
| Answer stream, user line, prompt mark | `js/display.py` | `Display`, `user_line`, `prompt` |
| Markdown and code as rows of coloured pieces | `js/rich_text.py`, `js/pieces.py`, `js/code_colours.py` | `render_markdown`, `Theme`, `coloured` |
| The row of a run of calls; one call whole | `js/tool_display.py` | `render_run`, `render_exchange`, `_Block` |
| Per-tool display declaration, result parsing | `js/toolkit/presentation.py`, `js/toolkit/tool_screen.py` | `Presentation`, `tool_output` |
| Reasoning unfolded, and in `-p` (stderr) | `js/reasoning_display.py` | `whole_thought`, `StderrReasoning` |
| Status-bar cost text | `js/usage_display.py` | `status_text` |
| Board panel at the top of the screen | `js/board_panel.py`, `js/board.py` | `BoardPanel`, `board.Received`, `screen._board_panel` |
| Network lines | `js/network_display.py` | `draw`, `install_sink` |
| Formats, palette, colour roles, themes | `js/fset.py` + `defaults/etc/fset` + `defaults/etc/themes/*` | `lookup`, `runs`, `hex_for`, `theme_path` |
| Every printed string (format source) | `js/messages.py` | `Message`, `STATUS_*`, `CALL_STATS`, `FOLD_HINT_EXPAND` |
| Output sanitiser (NOT key parsing) | `js/control_sequences.py` | `StreamCleaner`, `clean` |
| Cell widths, wrapping | `js/text_layout.py` | `cells`, `wrap_words`, `block_width` |
| Pickers | `js/picker.py` (model/provider), `js/session_picker.py`, `js/skill_picker.py` (prompt_toolkit); `js/login_tui*.py` (the `js auth login` app) | |
| MOTD, resume replay | `js/motd.py`, `js/resume_view.py` | |

## Input loop, turn queue, steering

`Repl._on_line(line)` gets every submitted line on the event loop, as Enter is
read. Nothing in it waits. It takes the first of these branches that applies:

1. **`repl_commands.handle_command`** takes the line when it is a command, its
   output going to the window it was typed in (`screen.writing_to`). Quit words
   (`exit`, `quit`, `:q`) are handled here. A `turn_state` command (`new`,
   `session`, `compact`, `cd`) is refused with `TURN_RUNNING` while a turn runs;
   `/compact auto on|off` goes through, and `/jail drop` refuses itself. An
   unknown `/word` is refused with "Unknown command" and is NOT sent to the
   model; `/usr/bin/x …` and `//x` are prose and are sent. A command runs on the
   loop. What would hold up the screen (a program, a request, a picker) is a
   coroutine it returns, which `Turns.run_command` runs, one at a time, beside
   the turns.
2. **A subagent window is on screen** (`SubagentWindows.on_screen()`): the line
   goes to that subagent with `SubagentWindow.send` (queued while it runs,
   otherwise a new turn on its session).
3. **Otherwise** `Turns.send` puts it at the end of `Turns.waiting`. With a turn
   running and `STEER_MODE` `now` (the default) it steers: the runtime takes it
   at the turn's next tool boundary (`Turns._take_steer`) as a
   `{"steered": True}` user message, and a line it never reached runs as one
   message right after the turn. Else it waits, and `QUEUED` says how much is
   ahead of it.

A prompt waits for the commands sent before it. `/cancel queued` drops what
waits (`Turns.drop`); after ^C or Esc it runs at once.

`STEER_MODE` takes the values `now | batch | one` (`setting_choices.STEER_MODES`):
- `batch`: a turn that starts takes every prompt that waits, up to the next
  command, as one message.
- `one`: each queued line is its own turn.

`Turns.advance` starts what can start: one turn at a time, as a supervisor job of
kind `turn`, which keeps `state.messages` single-writer. A turn runs:
- a prompt: typed lines, or an MCP channel push (already a user message);
- `_Work`: the agent's startup exchanges, or idle compaction from the cache
  keepalive;
- a wake, only with nothing waiting: a background `task` of the main agent
  finished unread, or something came for it on the board, and `SUBAGENT_WAKE`
  is on. After a stop, not before the next line or the next task that ends.

`Turns._start` builds the user message. It does these in order:
1. splits off `@path` and pasted-image attachments
   (`attach.split_repl_attachments`);
2. emits the `input` event (`on input` hooks);
3. expands `/skill name …` or a markdown `/cmd`;
4. snapshots the config with `state.config_for_turn` (so `/set` and `/model`
   take effect at the next turn, not mid-turn);
5. reads and encodes the attachments on a thread, so typing goes on;
6. adds the queued notes and calls `Turns.run_turn`, which saves the message
   (`conversation.append_turn`) and runs `Conversation.turn`.

**Cancel.** `Turns.run_turn` owns cancellation:
- Ctrl-C and Esc cancel the Task (`Turns.interrupt`).
- A turn that showed nothing, or only reasoning, with nothing typed since, is
  taken back: the user message is discarded, its echo leaves the scrollback
  (`Scrollback.take_back`), its line goes back to the input line, its notes are
  requeued and a `turn_aborted` mark is added.
- Any other is kept (`conversation.note_interrupted`): each call without a
  result gets the `tool-stopped` snippet, the `turn-interrupted` snippet
  follows as a user message, `TURN_INTERRUPTED_KEPT` is said and a
  `turn_interrupted` mark is added.

Esc, Ctrl-C and Ctrl-D do what they do in Claude Code, state for state
(`screen._cancel_turn`, `_ctrl_c`, `_ctrl_d`; the table is in the user guide). With
nothing to stop:
- Esc twice clears a line with text, into the history; on an empty line it opens
  the list of the user's messages to go back to (`Repl._on_rewind`);
- Ctrl-C clears a line with text, stops the main agent's background subagents
  (`Turns.stop_agents`) and arms exit; a second press quits;
- Ctrl-D twice on an empty line quits.

The second press counts within `EXIT_ARM_TIMEOUT` (0.8 s), and its hint stands as
long (`js/second_press.py`; the pickers use it too). A quit key asks first when
subagents, commands or terminals run in the background (`Repl._on_quit`).
`exit`/EOF cancel a running turn first, and the
screen closes only after it ends, so its output lands in the scrollback. A
terminal that closes (SIGHUP) and a SIGTERM end the session the same way
(`Repl._on_hangup`), waiting 3 s at most for a call nothing can interrupt; a js
still there after 10 s is killed with all it started
(`console.end_within_limit`).

**Startup order matters.** The keymap is loaded before the screen exists, so
changing `KEYBINDS_FILE` mid-session does nothing until restart. The jsrc is
replayed through the command table after `live_state`, with output discarded.
In that replay `model X` means `set MODEL X`, not `/model`. The banner (MOTD,
agent, model, prompt dir, session file, notices, rc and key errors) is printed
into the scrollback when `run` starts. Then `_show_resume` redraws the last
`RESUME_EXCHANGES` (3) exchanges by sending the events a turn sends, so they fold like
live ones, reasoning included.

## How output reaches the terminal

Nothing in the turn path writes straight to the terminal. In order:

1. The turn emits `output.OutputEvent`s: `answer`, `reasoning`, `tool_call`,
   `tool_result`, `call_stats`, `notice`, and others.
2. `sink_of` hands them to `ConsoleSink`, unless the telemetry has a sink of
   its own.
3. In the REPL, `ConsoleSink` draws in the window's `screen.Pane`
   (`Telemetry.pane`):
   - `reply` → a `display.Display` over a `Reply` block, which ends as an `Exchange` when reasoning came before it. Committed markdown
     blocks go through `Reply.commit`, and the open last block is redrawn with
     `Reply.update`, at most once per 0.1 s. Until the reply ends it is the last
     block, and whatever else is drawn goes above it.
   - `reasoning` → a `ReasoningBlock`.
   - `exchange` → an `Exchange`. It is drawn when the call starts, redrawn
     while it runs, and replaced in place when it ends.

   Each subagent's window, and the `/demo` window, has a pane of its own.
4. Any other `print` goes through `_ScreenStdout`, which marshals the write to
   the loop with `call_soon_threadsafe` and calls `Scrollback.append`.
   `isatty()` is True. Text is held until a newline arrives or 200 characters
   pile up.

`-p` has no screen. It streams to stdout and stderr, and the final answer is
printed once by `display.print_answer` (see `references/rendering-and-themes.md`).

## "It looks wrong on screen" → look here

| Symptom | Look at |
|---|---|
| Text overwritten, ghost characters, row shifted one column | `screen_scrollback._drawable` (it drops U+FE0E/FE0F, and skin tones on `TERM=linux`); `text_layout.cells`; any wide glyph in a `/fset` format |
| Prompt doubled, or output racing the input line | output must go through `_ScreenStdout` or the window's `Pane`. A write to `sys.__stdout__` or a raw `print` before `capture_stdio` or after it exits bypasses the screen. Check `screen.capture_stdio` and `Repl.run`'s `finally` order |
| Answer markdown wrong (stars, tables, chips, line breaks) | `rich_text.render_markdown`, `_Page` (`_text`, `_table`); `MARKDOWN`, `MARKDOWN_HARD_BREAKS`, `MARKDOWN_INLINE_PADDING` |
| Answer block redrawn or duplicated in the REPL | `Display._refresh` / `_commit`; `Reply.update` / `commit` |
| Tool header, key argument or other arguments wrong | `tool_display._Block.header`, `key_argument`, `_other_arguments`; the tool's `Presentation(...)` on its `Tool` row |
| A call is drawn whole where one counting row was expected (or the reverse) | `DEBUG`, `display.debugging`, `console.ToolTrace` |
| The row counts a call as the wrong thing | the tool's `Presentation.counts`, `tool_display.COUNTED`, `presentation.command_counts` |
| No line numbers, no diff, exit code missing | `tool_screen.tool_output`, `read_data`, `diff_data` |
| A folded row never unfolds on Ctrl-O | `console.ToolTrace` (the `whole` form), `Exchange.close`, `Scrollback.fold_target` / `toggle`, `Scrollback.foldable` |
| Reasoning shows, or Ctrl-O does not show it | `console._on_reasoning`, `ToolTrace.think`, `Scrollback._reply_ended`, `DEBUG` |
| Grey too dim, a colour wrong | `defaults/etc/fset` role → slot (`COLOR_DIM 14`, `COLOR_REASONING 94`, `COLOR_SEPARATOR 93`), the active theme's `PALETTE_nn`, `fset.hex_for`, `NO_COLOR` |
| Status bar field missing or cut | `/fset STATUS_FORMAT` (the bar's %-codes), `status_bar.status_line` (fields drop out in a fixed order), `Repl.status`, the `STATUS_*` formats |
| `ms finish= … tok/s` line missing | it shows only while `DEBUG` is on (`console.call_stats_fields`) |
| Any message's wording or colour | `/fset NAME` shows its format; `messages.py` has the `Message` |
| Old text disappears | `SCROLLBACK_LINES_MAX` (5000) trims from the top; unfolded spans add their rows |
| Tab does nothing | `replcomplete.JsCompleter.candidates`: prefix only; a token with `/` or `@` always gets path completion; `/set KEY <Tab>` completes values only for a key with choices (`setting_choices.for_setting`) |
| A key does nothing | `keys.ACTIONS` filters in `screen.build_app` handlers (e.g. Enter does nothing in vi mode; `cancel_turn` does nothing in vi insert mode); a `bind` in the keybindings file steals the key from every overlapping action |

## Mistakes agents make here

- **Calling `control_sequences.py` the key parser.** It sanitises model and tool
  *output*. Keys are decoded by prompt_toolkit; js only names them.
- **Adding a command without its `Message`.** `Command.doc` must be a
  `msgs.Message` (a `CMD_*` or `COMMAND_*` entry in `js/messages.py`).
- **Naming a handler that is not there.** A row names its code as text
  (`repl="repl_x_commands._cmd_x"`), so a typo shows only when the command
  runs; `tests/test_command_table.py` resolves every row.
- **Printing from a worker thread with `sys.__stdout__`.** That paints over the
  full-screen app. Use `print`/`msgs.say` (they go through `_ScreenStdout`), or
  `screen.writing(pane)` to aim at a window.
- **Touching `state.messages` outside the consumer.** Commands that change it
  are marked `turn_state=True` so they are refused mid-turn. Keep new ones that
  way.
- **Expecting `/set THEME`.** `THEME` is an fset entry: `/fset THEME paper`, or
  `"THEME": "paper"` in the `look` tab of settings.json. A theme holds only `fset PALETTE_nn #rrggbb` lines
  (comments and blank lines are allowed).
- **Expecting `~/.js/etc/fset` to merge.** It replaces `defaults/etc/fset` whole. To
  change single entries, put `"NAME": "value"` keys in the `look` tab of a settings.json.
- **Looking for in-app text search.** There is no `/lastlog` and
  no scrollback search: Ctrl-R searches input history. A mouse drag copies what
  it marks; to get long text out, use `/copy [N]` (the Nth-last
  answer to the clipboard), `/view [N]` (that answer in the editor) or read
  the chat's `session.txt`.
- **Testing from `/tmp` without the conftest.** `tests/conftest.py` isolates
  HOME. A test outside `tests/` needs `-p conftest` and `PYTHONPATH=tests`, or it
  writes into the real `~/.js` (see `references/testing.md`).

## Quick test recipe

```bash
just test-file tests/test_repl_harness.py      # REPL through the stub screen
uv run --extra test pytest -q tests/test_repl_harness.py tests/test_nonblocking_repl.py \
  tests/test_screen_lifecycle.py tests/test_screen_redraw.py tests/test_tool_display.py \
  tests/test_display_stream.py tests/test_reasoning_display.py tests/test_keys.py \
  tests/test_replcomplete.py tests/test_status_bar.py tests/test_window_ops.py \
  tests/test_subagent_windows.py tests/test_paste_collapse.py
```

These are fast (the first three files: 60 tests in about 3 s). To drive the REPL in a test:

```python
from repl_driver import run_async
from turn_driver import reply
from js import runtime
from js.config import from_env

def test_hi(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    async def fake_stream(**kw):
        kw["on_text"]("hello"); return reply(text="hello")
    monkeypatch.setattr(runtime.model_client, "stream_model_async", fake_stream)
    run_async(monkeypatch, from_env(), ["say hi"], wait=True)
    assert "hello" in capsys.readouterr().out
```

## Source map

```
js/repl.py                 start_repl, Repl, Turns (queue/steer), status data, resume
js/repl_state.py           ReplState, QUIT_WORDS
js/commands.py             COMMANDS, the one table of js NAME and /NAME
js/repl_commands.py        handle_command, run_command, /help /load /alias, rc replay
js/repl_*_commands.py      agent hook job model session settings window workspace commands
js/repl_shell_commands.py  js NAME run from the REPL, in a child process
js/setcmd.py               /set /fset /on implementations
js/prompt_commands.py      etc/commands/*.md markdown commands
js/replcomplete.py         Tab completion
js/keys.py                 actions, default keymap, keybindings file
js/exline.py               vi ':' ex line
js/pastes.py               pastes and images in the input line
js/clipimage.py            clipboard image key
js/screen.py               layout, key handlers, Windows, stdout capture, screen adapters
js/frame.py                a key's bindings, frames written by the rows that changed
js/screen_scrollback.py    Scrollback, Reply, Exchange, ReasoningBlock, folding, trim
js/mouse.py                wheel, mouse selection
js/copy_rows.py            what a copy takes of a drawn row
js/clipboard.py            /copy and the mouse's clipboard
js/status_bar.py           status bar
js/subagent_windows.py     subagent windows
js/output.py               OutputEvent, sinks
js/console.py              ConsoleSink, ToolTrace (runs of calls, live tail)
js/display.py              answer stream, user line, prompt
js/rich_text.py            markdown
js/pieces.py               rows of coloured pieces, wrapping, theme roles
js/code_colours.py         code in a Pygments style
js/tool_display.py         a run's row, a call whole
js/toolkit/presentation.py per-tool Presentation
js/toolkit/tool_screen.py  result parsing
js/reasoning_display.py    reasoning unfolded, and on stderr in -p
js/usage_display.py        status bar cost
js/network_display.py      network lines
js/fset.py                 formats, palette, colours, themes
js/messages.py             every printed message (the fset formats)
js/control_sequences.py    output sanitiser
js/text_layout.py          cells, wrapping, width
js/picker.py js/session_picker.py js/skill_picker.py js/login_tui*.py   pickers, js auth login
js/motd.py js/resume_view.py   MOTD, resume replay
defaults/etc/fset              stock fset entries
defaults/etc/themes/           bitchx claude crush github paper splash3
defaults/settings.json     stock values of every display setting (tab look)
defaults/etc/help/fset.txt     /help fset NAME text
tests/repl_driver.py       REPL test driver
```
