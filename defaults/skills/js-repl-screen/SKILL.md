---
name: js-repl-screen
description: js terminal REPL: slash commands (`/set`, `/model`, `/fset`, `/window`), key bindings, steering and ^C, paste and input, subagent windows, scrollback and folding, the status bar, themes, how tool output and reasoning render, and REPL tests with tests/repl_driver.py. Load when anything looks wrong on screen or a slash command or key misbehaves.
paths:
  - js/{repl*,screen*,status_bar,board_panel,terminal_background,display,console,keys,replcomplete,control_sequences,text_layout,tool_display,reasoning_display,usage_display,network_display,kernel_display,login_tui*,picker,exline,subagent_windows,fset,motd}.py
  - defaults/themes
  - defaults/fset
  - tests/repl_driver.py
---

# js REPL and screen

The REPL is one prompt_toolkit full-screen `Application` running on one asyncio
loop. That loop also runs the main turn and every subagent. There is one REPL;
the old `--tui` / `--blocking` split is gone, and `js --tui` is an unknown
argument. Everything below comes from the code. Where `docs/` disagrees, the
code is right.

Detail lives in four reference files next to this one:

| File | Read it for |
|---|---|
| `references/commands-and-keys.md` | every slash command with its file, markdown commands, aliases, Tab completion, key bindings, the keybindings file, the vi `:` ex line, paste and image handling |
| `references/rendering-and-themes.md` | the path from a stream event to the terminal, tool, reasoning and usage rendering, every display setting, the `/fset` format, themes and colours |
| `references/screen-and-windows.md` | the screen layout, scrollback spans and folding, the status bar, `Windows` and subagent windows, the `/window` ops |
| `references/testing.md` | `tests/repl_driver.py`, a test that passes as written, driving a real REPL in a pty, `screen.log` |

Two runnable files sit in `examples/`. `examples/repl_turn_example.py` is an end-to-end REPL test you can copy into `tests/`. `examples/drive_repl_pty.py` drives a real `js` REPL in a pty against a recorded stream.

## The shape in one screen

```
start_repl (js/repl.py)                    once per process
  run_assembly.from_env / resume / settle  -> cfg, prompt_spec, system
  keys.load(keys_file)                     -> keymap (read ONCE)
  live_state(...)                          -> ReplState (js/repl_state.py)
  repl_commands.run_rc_commands            -> jsrc lines replayed as commands
  Repl(...).run() under owning_loop
    screen.build_app(...)                  -> Application + window 1 Scrollback
    telemetry.{display,reasoning,exchange}_factory -> draw into the scrollback
    screen.capture_stdio                   -> sys.stdout/stderr = the scrollback
    _turn_consumer task                    -> runs queued lines one at a time
    status_bar.tick task                   -> repaints 10x/s busy, 1x/s idle
  print_resume_hint; maybe exec_session (/session, /new re-exec js)
```

The screen has these regions, top to bottom (`screen.build_app`):
the board panel (what the main agent's seat received on the board, only
once something came; `js/board_panel.py`) → scrollback windows (one or more `Windows` panes) → status bar (1 row) →
input buffer (wraps, grows to half the screen) → exit-armed hint (only while
armed) → `:` ex line (vi, only while focused) → search toolbar. A
`MultiColumnCompletionsMenu` floats at the cursor. `full_screen=True`,
`mouse_support=False`, `ColorDepth.DEPTH_24_BIT` always.

## Who owns what

| Part | Module | Key names |
|---|---|---|
| Startup, input loop, queue, steering, status-bar data, resume replay | `js/repl.py` | `start_repl`, `Repl.run`, `_on_line`, `_turn_consumer`, `_supervised_turn`, `_do_turn`, `_status_bar_line`, `_show_resume` |
| Live session state, `Command` row, `ReplAssembly`, `LIVE_STATE_LOCK` | `js/repl_state.py` | `ReplState.config_for_turn`, `QUIT_WORDS` |
| Command table, dispatch, `/help` `/load` `/alias`, jsrc replay | `js/repl_commands.py` | `COMMANDS`, `_ROWS`, `handle_command`, `run_command` |
| The other commands, by area | `js/repl_{agent,hook,job,model,session,settings,window,workspace}_commands.py` | each exports `COMMANDS` |
| `/set` `/fset` `/on` back ends | `js/setcmd.py` | `set_command`, `fset_command`, `on_command` |
| Markdown commands (`etc/commands/*.md`) | `js/prompt_commands.py` | `discover`, `expand` |
| Layout, key handlers, `Windows`, stdout capture, screen adapters | `js/screen.py` | `build_app`, `bind_actions`, `Windows`, `_ScreenStdout`, `ScreenLive`, `ScreenExchange`, `ScreenReasoningDisplay` |
| Scrollback blocks, replaceable spans, folding, trimming, drawing only the rows on screen | `js/screen_scrollback.py` | `Scrollback`, `ScrollbackControl`, `AnswerSpan`, `ReasoningBlock` |
| Status bar text and style | `js/status_bar.py` | `status_line`, `turn_centre`, `tick` |
| Subagent windows | `js/subagent_windows.py` | `SubagentWindows`, `SubagentWindow` |
| Key actions, default keymap, keybindings file | `js/keys.py` | `ACTIONS`, `default_keymap`, `load`, `keys_file` |
| Tab completion | `js/replcomplete.py` | `JsCompleter.candidates` |
| Large pastes → `[paste #N …]` | `js/pastes.py` | `insert`, `expand` |
| Clipboard image → `[image #N]` | `js/clipimage.py` | `key_bindings`, `read_image` |
| vi `:` ex line | `js/exline.py` | `run_ex`, `EX_COMMANDS` |
| Output event shape and sinks | `js/output.py` | `OutputEvent`, `emit`, `sink_of` |
| Draws events (answer, reasoning, tools, stats) | `js/console.py` | `ConsoleSink`, `ToolTrace` |
| Answer stream and markdown, user line, prompt mark | `js/display.py` | `Display`, `render_markdown`, `user_line`, `prompt` |
| Tool exchange blocks | `js/tool_display.py` | `render_exchange`, `_Block` |
| Per-tool display declaration, result parsing | `js/toolkit/presentation.py`, `js/toolkit/tool_screen.py` | `Presentation`, `call_kind`, `tool_output` |
| Reasoning in `-p` (stderr) | `js/reasoning_display.py` | `StderrReasoning`, `grey` |
| Status-bar cost text | `js/usage_display.py` | `status_text` |
| Board panel at the top of the screen | `js/board_panel.py`, `js/board.py` | `BoardPanel`, `board.Received`, `screen._board_panel` |
| Kernel panel, network lines | `js/kernel_display.py`, `js/network_display.py` | |
| Formats, palette, colour roles, themes | `js/fset.py` + `defaults/fset` + `defaults/themes/*` | `lookup`, `runs`, `hex_for`, `theme_path` |
| Every printed string (format source) | `js/messages.py` | `Message`, `STATUS_*`, `CALL_STATS`, `FOLD_HINT_EXPAND` |
| Output sanitiser (NOT key parsing) | `js/control_sequences.py` | `StreamCleaner`, `clean` |
| Cell widths, wrapping | `js/text_layout.py` | `cells`, `wrap_words`, `block_width` |
| Pickers | `js/picker.py` (model/provider), `js/session_picker.py`, `js/skill_picker.py` (prompt_toolkit); `js/login_tui*.py` (the `js --login` app) | |
| MOTD, resume replay | `js/motd.py`, `js/resume_view.py` | |
| Transcript / `screen.log` | `js/transcript.py` | `TranscriptLogSink`, `TranscriptSink` |

**Old names you will meet in notes and old sessions:** `js/tui.py` is gone; the
only REPL screen is `js/screen.py`. `js/colors.py` is gone; colour is `js/fset.py`
(`fg`, `strong`, `hex_for`) over `defaults/fset`. `js/presentation.py` is now
`js/toolkit/presentation.py`. `defaults/config/themes` is now `defaults/themes`.
`tests/repl_harness.py` is now `tests/repl_driver.py`, and its tests are in
`tests/test_repl_harness.py`. `--blocking` and `--tui` no longer exist.

## Input loop, turn queue, steering

`Repl.run._on_line(line)` gets every submitted line, after
`pastes.expand(...).strip()`. It takes the first of these branches that applies:

1. **A subagent window is on screen** (`child_windows.on_screen()`): a table
   command runs there, and its output goes to that window
   (`screen.writing_to`). Anything else goes to that subagent with
   `SubagentWindow.send` (queued while it runs, otherwise a new turn on its
   session).
2. **A turn-state command while a turn runs** (`Command.turn_state`: `new`,
   `session`, `compact`, `cd`): refused with `TURN_RUNNING`. `/compact auto
   on|off` goes through; `/jail drop` refuses itself.
3. **`repl_commands.handle_command`** runs on an executor thread, under
   `LIVE_STATE_LOCK`. If it handled the line, that is the end of it. Quit words
   (`exit`, `quit`, `:q`) are handled here. An unknown `/word` is refused with
   "Invalid command" and is NOT sent to the model; `/usr/bin/x …` and `//x` are
   prose and are sent. `/cancel queued` is a table command like the rest: it
   drops the queue and the steer inbox on the loop (`ReplState.drop_pending`)
   and leaves the running turn alone, typed, through an alias or `/load`, or
   as an `on` handler.
4. **A turn is running and `STEER_MODE` is `now`** (the default): the line is
   appended to `steer_inbox`. The runtime takes it at the turn's next tool
   boundary (`take_steer`) as a `{"steered": True}` user message. A line it
   never reached runs as one message right after the turn.
5. **Otherwise** the line goes on `asyncio.Queue`, and `QUEUED` prints if
   something is ahead of it.

`STEER_MODE` takes the values `now | batch | one` (`setting_values.STEER_MODES`):
- `batch`: when the consumer takes a line, it joins every queued string into
  one message.
- `one`: each queued line is its own turn.

`_turn_consumer` is the only writer of `state.messages`; that is why turns are
serialised. Each item becomes `sup.spawn(_do_turn(...), kind="turn")`. An item
can be:
- a string (a typed line);
- a dict (an MCP channel push, already a user message);
- a callable (the agent's startup exchanges, or idle compaction from the cache
  keepalive);
- `_WAKE`, queued when a background `task` of the main agent finished unread
  and `SUBAGENT_WAKE` is on.

`_supervised_turn` builds the user message. It does these in order:
1. splits off `@path` and `[image #N]` attachments
   (`attach.split_repl_attachments`);
2. emits the `input` event (`on input` hooks);
3. expands `/skill name …` or a markdown `/cmd`;
4. snapshots the config with `state.config_for_turn` (so `/set` and `/model`
   take effect at the next turn, not mid-turn);
5. adds the queued notes, logs `transcript_user`, and spawns the job.

**Cancel.** `_do_turn` owns cancellation:
- Ctrl-C or Esc cancels the Task.
- If the turn made progress, it is kept with `TURN_INTERRUPTED_KEPT`, the
  orphaned tool calls are balanced and a `turn_interrupted` mark is added.
- Otherwise the user message is discarded (`TURN_ABORTED`), its notes are
  requeued and a `turn_aborted` mark is added.

Ctrl-C (`interrupt`) does several things depending on state (`screen._ctrl_c`):
- it cancels the turn and drops the queue;
- if nothing ran (idle, or the turn is already cancelling and waits on a tool
  call: the first such press says which), it clears a non-empty input line
  and arms exit;
- on an empty line, a second press within `EXIT_ARM_TIMEOUT` (2.0 s) quits.

Ctrl-D quits on an empty line. `exit`/EOF cancel a running turn first, and the
screen closes only after it ends, so its output lands in the scrollback.

**Startup order matters.** The keymap is loaded before the screen exists, so
changing `KEYBINDS_FILE` mid-session does nothing until restart. The jsrc is
replayed through the command table after `live_state`, with output discarded.
In that replay `model X` means `set MODEL X`, not `/model`. The banner (MOTD,
agent, model, prompt dir, session file, notices, rc and key errors) is printed
into the scrollback when `run` starts. Then `_show_resume` redraws the last
`RESUME_EXCHANGES` (3) exchanges through the same tool trace, so they fold like
live ones.

## How output reaches the terminal

Nothing in the turn path writes straight to the terminal. In order:

1. The turn emits `output.OutputEvent`s: `answer`, `reasoning`, `tool_call`,
   `tool_result`, `call_stats`, `notice`, and others.
2. `sink_of` fans them out to `TranscriptSink` (which writes `screen.log`)
   and then `ConsoleSink`.
3. In the REPL, `ConsoleSink` uses the three telemetry factories `Repl.run`
   installs:
   - `display_factory` → `screen.reply_display`: a `display.Display` with
     `screen.ScreenLive`. Committed markdown blocks go through
     `Scrollback.answer_commit`, and the open last block is redrawn with
     `answer_update`, at most once per 0.1 s. Until the reply ends, notices
     for that scrollback wait (`Scrollback.notice`).
   - `reasoning_factory` → `ScreenReasoningDisplay` → `ReasoningBlock`.
   - `exchange_factory` → `ScreenExchange` → `AnswerSpan`. The span is drawn
     when the call starts, redrawn while it runs, and replaced in place when it
     ends.

   A subagent's window, and the `/demo` window, get the same three on their
   own scrollback through `screen.drawing_into(telemetry, loop, scrollback,
   app)`.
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
| Prompt doubled, or output racing the input line | output must go through `_ScreenStdout` / the factories. A write to `sys.__stdout__` or a raw `print` before `capture_stdio` or after it exits bypasses the screen. Check `screen.capture_stdio` and `Repl.run`'s `finally` order |
| Answer markdown wrong (stars, tables, chips, line breaks) | `display.render_markdown`, `_Markdown`, `_FoldingTable`; `MARKDOWN`, `MARKDOWN_HARD_BREAKS`, `MARKDOWN_INLINE_PADDING` |
| Answer block redrawn or duplicated in the REPL | `Display._refresh` / `_commit`; `Scrollback.answer_update` / `answer_commit` / `_render_span` |
| Tool header, key argument or other arguments wrong | `tool_display._Block.header`, `key_argument`, `_other_arguments`; the tool's `Presentation(...)` on its `Tool` row |
| Tool shows a panel where a one-line row was expected (or the reverse) | `tool_screen.call_kind`, `tool_display._finished_brief`, `TOOLS_DISPLAY`, `TOOLS_QUIET`, `SHELL_QUIET` |
| No line numbers, no diff, exit code missing | `tool_screen.tool_output`, `read_data`, `diff_data` |
| A folded row never unfolds on Ctrl-O | `console.ToolTrace` (the `whole` form), `AnswerSpan.render`, `Scrollback.fold_target` / `toggle`, `Scrollback.foldable` |
| Reasoning leaks, never folds, or folds too early | `console._on_reasoning`, `ReasoningBlock.render` / `answer_started`, `REASONING_DISPLAY` |
| Grey too dim, a colour wrong | `defaults/fset` role → slot (`COLOR_DIM 14`, `COLOR_REASONING 94`, `COLOR_SEPARATOR 93`), the active theme's `PALETTE_nn`, `fset.hex_for`, `NO_COLOR` |
| Status bar field missing or cut | `/fset STATUS_FORMAT` (the bar's %-codes), `status_bar.status_line` (fields drop out in a fixed order), `repl._status_bar_line`, the `STATUS_*` formats |
| `ms finish= … tok/s` line missing | `console.call_stats_visible`: in the REPL it shows only at `NET_DISPLAY` ≥ 3 |
| Any message's wording or colour | `/fset NAME` shows its format; `messages.py` has the `Message` |
| Old text disappears | `SCROLLBACK_LINES_MAX` (5000) trims from the top; unfolded spans add their rows |
| Tab does nothing | `replcomplete.JsCompleter.candidates`: prefix only; a token with `/` or `@` always gets path completion; `/set KEY <Tab>` completes values only for `EFFORT` |
| A key does nothing | `keys.ACTIONS` filters in `screen.build_app` handlers (e.g. Enter does nothing in vi mode; `cancel_turn` only works while a turn runs and the menu is closed); a `bind` in the keybindings file steals the key from every overlapping action |

## Mistakes agents make here

- **Calling `control_sequences.py` the key parser.** It sanitises model and tool
  *output*. Keys are decoded by prompt_toolkit; js only names them.
- **Adding a command without its `Message`.** `Command.doc` must be a
  `msgs.Message` (a `CMD_*` entry in `js/messages.py`). A verb named in the
  `/help` order tuple in `repl_commands.py` with no row raises at import.
- **Printing from a worker thread with `sys.__stdout__`.** That paints over the
  full-screen app. Use `print`/`msgs.say` (they go through `_ScreenStdout`), or
  `screen.writing(scrollback)` to aim at a window.
- **Touching `state.messages` outside the consumer.** Commands that change it
  are marked `turn_state=True` so they are refused mid-turn. Keep new ones that
  way.
- **Expecting `/set THEME`.** `THEME` is an fset entry: `/fset THEME paper`, or
  `"THEME": "paper"` in the `look` tab of settings.json. A theme holds only `fset PALETTE_nn #rrggbb` lines
  (comments and blank lines are allowed).
- **Expecting `~/.js/etc/fset` to merge.** It replaces `defaults/fset` whole. To
  change single entries, put `"NAME": "value"` keys in the `look` tab of a settings.json.
- **Looking for in-app text search or mouse copy.** There is no `/lastlog` and
  no scrollback search: Ctrl-R searches input history. The app is full-screen
  with mouse support off. To get long text out, use `/copy [N]` (the Nth-last
  answer to the clipboard), `/view [N]` (that answer in the editor) or read
  the chat's `screen.log`.
- **Testing from `/tmp` without the conftest.** `tests/conftest.py` isolates
  HOME. A test outside `tests/` needs `-p conftest` and `PYTHONPATH=tests`, or it
  writes into the real `~/.js` (see `references/testing.md`).
- **Trusting `docs/nonblocking-windows.md`.** It is a design note. `set_row`
  events, event `source`/`args`, an irciipy default script and `/window close`
  do not exist. The op is `/window kill`.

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
js/repl.py                 start_repl, Repl.run, _on_line, queue/steer, status data, resume
js/repl_state.py           ReplState, Command, ReplAssembly, LIVE_STATE_LOCK, QUIT_WORDS
js/repl_commands.py        COMMANDS table, handle_command, run_command, /help /load /alias, rc replay
js/repl_*_commands.py      agent hook job model session settings window workspace command rows
js/setcmd.py               /set /fset /on implementations
js/prompt_commands.py      etc/commands/*.md markdown commands
js/replcomplete.py         Tab completion
js/keys.py                 actions, default keymap, keybindings file
js/exline.py               vi ':' ex line
js/pastes.py               bracketed paste collapse
js/clipimage.py            clipboard image key
js/screen.py               layout, key handlers, Windows, stdout capture, screen adapters
js/screen_scrollback.py    Scrollback, AnswerSpan, ReasoningBlock, folding, trim
js/status_bar.py           status bar
js/subagent_windows.py     subagent windows
js/output.py               OutputEvent, sinks
js/console.py              ConsoleSink, ToolTrace (folding, live tail)
js/display.py              answer stream, markdown, user line, prompt, theme roles
js/tool_display.py         tool exchange blocks
js/toolkit/presentation.py per-tool Presentation
js/toolkit/tool_screen.py  call kind, result parsing
js/reasoning_display.py    -p reasoning on stderr
js/usage_display.py        status bar cost
js/kernel_display.py       kernel panel
js/network_display.py      network lines
js/fset.py                 formats, palette, colours, themes
js/messages.py             every printed message (the fset formats)
js/control_sequences.py    output sanitiser
js/text_layout.py          cells, wrapping, width
js/picker.py js/session_picker.py js/skill_picker.py js/login_tui*.py   pickers, js --login
js/motd.py js/resume_view.py js/transcript.py   MOTD, resume replay, screen.log
defaults/fset              stock fset entries
defaults/themes/           bitchx claude crush github paper splash3
defaults/settings.json     stock values of every display setting (tab look)
defaults/help/fset.txt     /help fset NAME text
tests/repl_driver.py       REPL test driver
```
