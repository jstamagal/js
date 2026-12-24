# Rendering: answers, reasoning, tools, usage; /fset and themes

## From stream event to terminal

`js/output.py` defines the single output shape, `OutputEvent(name, fields)`. The module docstring lists every event name and its fields. `sink_of(telemetry)` gives the telemetry's own `sink`, else a `Fanout` holding one `ConsoleSink`.

| What happens | Who emits it | Event |
|---|---|---|
| a model call starts | `turn_stream.StreamSink.__init__` | `stream_open` |
| a text delta arrives | `StreamSink.text` | `answer_started` when the answer begins or resumes after reasoning, then `answer(text, markdown, suppressed)` |
| a reasoning delta arrives | `StreamSink.reasoning` | `reasoning(text, level, suppressed)`; `level` = `REASONING_DISPLAY` clamped to 0-3 |
| a call ends | `StreamSink.close` / `close_reasoning` | `answer_end`, `reasoning_end(tokens)` |
| a tool call starts | `turn_dispatch._run_call` → `console.trace_call` | `tool_call` |
| a tool returns | `console.trace_result` | `tool_result`, with the result parsed once by `tool_screen.tool_output` |
| usage and finish | `turn_call` after the stream | `call_stats(label, elapsed_s, finish, tool_calls, tokens, first_token_s, prompt_tokens, cached_tokens, trace, suppressed)` |
| the turn header | `runtime._trace_banner` (only when `TRACE` is on) | `run_line(fields)` |

`console.ConsoleSink.emit` hands each event to its `_on_<name>` method, less those an `on ^EVENT` handler keeps back (`events.DEFAULT_OUTPUT`):

- **`_on_answer`** first settles any open tool fold. It then gets a `display.Display`: from `telemetry.pane.reply(markdown)` (the REPL screen), or else `Display.for_stream` over `telemetry.answer_stream` or `sys.stdout`.
- **`_on_reasoning`** drops the event at level 0 or when it is suppressed. Otherwise it uses `telemetry.pane.reasoning(level)`, or else `reasoning_display.StderrReasoning`.
- **`_on_tool_call` / `_on_tool_result`** go to `ToolTrace`.
- **`_on_call_stats`** prints `CALL_STATS`. **`_on_run_line`** prints `RUN_LINE`.
- The rest: notices, network and retry lines, `subagent_start` / `subagent_end`, kernel events (`kernel_display`), `user_echo` (`display.user_line`) and `turn_rule` (`display.turn_rule`).

### The answer (`js/display.py`)

- **Cleaning.** `Display` passes every chunk through one `control_sequences.StreamCleaner`.
- **Pretty mode** (it has a live surface, i.e. `MARKDOWN on`):
  - The text builds up as source.
  - `_refresh` commits every finished top-level block once (`render_markdown` → `live.commit`) and redraws only the last, open block (`live.update`).
  - Redraws are capped at one per 0.1 s; a trailing timer draws anything that arrived in between.
  - In a hidden window it draws once, which marks the window active, then collects the text (`HIDDEN_TEXT_MAX`) until the window is shown or the answer ends.
- **Plain mode** (`MARKDOWN off`): `_PlainFlow` word-wraps the text under the speaker mark as it arrives.
- **`render_markdown`** is a rich `Console` that renders to a string, in truecolor, with no colour under `NO_COLOR`.
  - It uses markdown-it with HTML off and tables and strikethrough on.
  - `_Markdown` keeps `*`, `_`, `~~`, escapes and entities as written. `**x**` becomes bold with its stars removed.
  - Inline code gets `MARKDOWN_INLINE_PADDING` on each side.
  - With `MARKDOWN_HARD_BREAKS on`, a single newline breaks the line.
  - Tables are `_FoldingTable`: cells wrap, and a table that still does not fit is drawn one row at a time, with `TABLE_RULE` between rows.
  - Styles come from `_markdown_styles(theme())`.
- **Speaker marks** come from the fset entries `MARK_USER`, `MARK_AGENT` and `MARK_GAP`, drawn in `COLOR_USER_MARK` / `COLOR_AGENT_MARK`. `display.prompt()` is the user mark, and it is also the input prompt.
- **`display._THEME_ROLES`** maps the `COLOR_*` entries to rich roles.

### REPL vs `-p`

- **REPL.** `Repl.run` hands the turn window 1's `screen.Pane` as `telemetry.pane` (see `screen-and-windows.md`). The answer width is the terminal's columns − 1, and at least 20.
- **`-p` without `--debug`** (`prompt_run`): stdout is captured.
  - With `TRACE` on, tool exchanges and stats go to stderr.
  - Reasoning goes to stderr through `StderrReasoning`.
  - At the end, `display.print_answer` prints the answer once. On a tty it renders through `TtyLive`, which redraws by moving the cursor up and erasing below.
- **`-p --debug`**: the user lines, the trace and the answer stream live to stdout, reasoning to stderr.
- **Colour off a terminal.** `msgs.for_stream()` strips colour from anything that is not written to a colour terminal.

## Tool exchanges (`js/tool_display.py`)

### The block

- **The rail** is `EXCHANGE_RAIL` (`▌`) in the colour of the state. A finished call comes out ok, as an answer of no, or as an error (`js/toolkit/outcome.py`, read through `tool_screen.outcome_of`; the same rule feeds `--json-stream`, `session.txt` and toolstats): running is `COLOR_WARN`, ok `COLOR_OK`, no `COLOR_WARN`, error `COLOR_ERROR`. An answer of no is a shell exit `SHELL_ANSWER_EXITS` lists for the command that set it (rg or grep 1 "no match", diff 1, test 1, ...), so red is only an error.
- **The width** is `text_layout.block_width()`, which is the terminal width − 1.
- **The header** is built in this order:
  1. the mark: `EXCHANGE_MARK_RUNNING` `…`, `EXCHANGE_MARK_OK` `✓`, `EXCHANGE_MARK_NO` `−` or `EXCHANGE_MARK_FAILED` `✗`, in `EXCHANGE_HEADER_STYLE`;
  2. ` name ` in `COLOR_TOOL` on `COLOR_PANEL`;
  3. the key argument in `EXCHANGE_ARGUMENT_STYLE`;
  4. two spaces, then the other arguments in `COLOR_DIM`.

  A long header wraps and is never cut. An optional tail row follows `TOOL_RESULT_LEAD` `⎿`.
- **Key argument** (`key_argument`): the first non-empty argument that `Presentation.key` names.
  - A path is shortened (relative under the cwd, else `~/`) and keeps its tail.
  - Other values keep their head.
  - The cut is marked with `DISPLAY_ELLIPSIS`.
- **Other arguments** are shown as a note (range, lines or edits) followed by `(k=v, …)`. Each value is cut at `ARGUMENT_CHARACTERS_MAX` (40). Below level 3, the arguments in `unlisted` are left out.
- **The panel** is drawn in `COLOR_TOOL_OUTPUT` on `COLOR_PANEL`.
  - An error result is drawn in `COLOR_ERROR`, and stderr lines in `COLOR_WARN`.
  - Line numbers are dim.
  - Code is highlighted with `fset.code_style()` (the `CODE_STYLE` entry), using the lexer from `Presentation.lexer` or from the path.
- **The metrics footer** is `[failed · L of N tries left · ][exit N · ]N lines[ of M][ · K shown] · size`; for an answer of no, what the exit means (`no match`) stands in place of `exit N`.
- **Hidden lines** are summarised as `… {count} lines hidden` (`TOOL_MORE_LINES`).

### Levels (`TOOL_DISPLAY`, stock 1)

| Level | Shows |
|---|---|
| 0 | nothing |
| running | header + `running Xs`; from level 2 also the program; a live output tail up to `SHELL_LIVE_LINES_MAX` (6) rows for tools with `live=True` (shell) |
| 1 | `_finished_brief`, chosen by `tool_screen.call_kind`: quiet → header only (folded with its neighbours); command → last line as tail; failed command → `exit N · last line` in `COLOR_ERROR`; an answer of no → what it means (`no match`) in `COLOR_WARN`; diff → summary + numbered diff capped at `TOOL_PREVIEW_LINES` (12); `said` → its text; else a capped panel |
| 2 | `_finished_full`: header, program, result, capped at `TOOL_PREVIEW_LINES` |
| 3 | everything, whole header |

**`call_kind`** decides the shape:
- `quiet` when the tool is in `TOOL_QUIET`;
- `agent` when the call has a `tasks` list;
- `quiet` when `Presentation.quiet_when` is true (for shell: every command is in `SHELL_QUIET`, the command is one line, writes nowhere (`>`), runs nothing else (`&`, `$(...)`, backticks) and no argument makes it change something, as `find -delete` or `git branch -D`);
- otherwise `Presentation.kind` (`loud`, `command` or `diff`).

### A run of calls (`console.ToolTrace`)

- **When calls share a row:** at level 1, on the screen, for every call but those `tool_screen.stands_alone` names (a message said, pictures).
- **The row:** `render_run` counts the calls by `Presentation.counts`, in the words of `tool_display.COUNTED` (`read 3 files, ran 4 commands · 1 failed`). Under it each failed call shows the last `_FAILURE_LINES` lines of its error, and a command that has run a while the tail of its output.
- **When a run ends:** `settle()` closes it before an answer, before reasoning, before a call that stands alone, and before a subagent's row (`ConsoleSink._subagent`: one row, redrawn when it ends).
- **Ctrl-O unfolds:** on the screen, every result below level 3 also hands its level-3 whole form to `exchange_close(span, rendered, expanded)`: as a `screen_scrollback.Whole`, drawn the first time it is unfolded (a short preview at level 2 at once, to see whether it hides anything). The marked row then shows `FOLD_HINT_EXPAND` (`▸ {key} to expand`) and Ctrl-O unfolds it.
- **Off the screen** (plain stdout), nothing folds: each call is printed once when it ends.

### Per-tool declaration (`js/toolkit/presentation.py`)

`Presentation` has these fields: `key`, `body`, `lexer`, `body_is_file`, `unlisted`, `said`, `note` (`range|lines|edits`), `kind` (`loud|command|diff`), `quiet_when`, `result` (`text|command|file|diff`), `counts` and `live`.

- Each tool declares one on its `Tool(...)` row (`js/toolkit/core.py`). `tool_screen.declared(name)` looks it up, and an unknown name gets `GENERIC`.
- Stock examples:
  - shell: `key=("command",)`, `kind="command"`, `result="command"`, `quiet_when=looks_around`, `live=True`.
  - read: `note="range"`, `result="file"`.
  - write: `body="content"`, `body_is_file=True`, `kind="diff"`.
  - patch: `kind="diff"`, `result="diff"`.

`tool_screen.tool_output` parses the result:
- it strips the `<retry>` note;
- for commands, it strips the closing `[exit N, X.Xs]` line and keeps the exit apart;
- it reads `N|` gutters from file results;
- it turns a unified diff into numbered `added` / `removed` rows.

To change how one tool looks, edit its `Presentation`. To change how every tool looks, edit `tool_display`.

### Kernel and network

- **Kernel** (`kernel_display`): a rich panel with sections such as `code`, `out` and `error`, controlled by `KERNEL_VERBOSITY` (`quiet|normal|verbose`). On the screen at `TOOL_DISPLAY` 1 the run's row stands for it unless it is `verbose` (`ToolTrace.counts_cell`). Each section is capped at `KERNEL_LINES_MAX` (24), but only on the screen, where it becomes a fold through `Pane.folded`.
- **Network** (`network_display`): a line shows when `NET_DISPLAY` ≥ its level. In `-p`, the countdown is one stderr row redrawn with `\r\033[2K`.

## Reasoning

| `REASONING_DISPLAY` | Screen (`screen_scrollback.ReasoningBlock`) | `-p` (`StderrReasoning`) |
|---|---|---|
| 0 | nothing | nothing |
| 1 (stock) | streams open, collapses to `N tok reasoning  KEY to expand` when the answer starts (unless toggled by hand) | heading, text, `N tok reasoning` |
| 2 | stays open, heading without count | as 1 |
| 3 | stays open, heading with count | as 1 |

- **Colour:** the body is `COLOR_REASONING` (`reasoning_display.grey`).
- **Formats:** `REASONING_HEADING`, `REASONING_COUNT`, and `FOLD_HINT_EXPAND` for the key hint.
- **In the chat:** `session.txt` has no reasoning at any level; `session.jsonl` keeps it on the assistant message.
- **What arrives at all** is decided upstream: `ANTHROPIC_THINKING_DISPLAY` and `CLAUDE_PROXY_INCLUDE_REASONING`.

## Usage, stats and the status bar

- **`CALL_STATS`** is `{label}{ms}ms  finish={finish}  tool_calls={tool_calls}  {tokens} tok{speed}{ttft}{cache}`; `{speed}` is `stats.rate`, tokens a second from the first token to the last, left out for a reply that came in one piece. Whether it shows is decided by `console.call_stats_fields`:
  - in the REPL (a network sink is installed): only at `NET_DISPLAY` ≥ 3;
  - elsewhere: when `TRACE` is on.
- **`RUN_LINE`** is `run  host= model= key= wire= provider= base= ctx= max_out= …`. It is printed only when `TRACE` is on (stock `on`).
- **The status bar cost** comes from `usage_display.status_text`: `$x.xxxx` under $1, else `$x.xx`, with a `+` when some calls were unpriced. With no price it shows `Nk tok`.
- **The status bar layout** is in `screen-and-windows.md`.

## Display settings (stock values from `defaults/settings.json`, tab `look`)

| Setting | Stock | Effect |
|---|---|---|
| `TOOL_DISPLAY` | 1 | exchange level 0-3 |
| `TOOL_PREVIEW_LINES` | 12 | rows before "lines hidden" |
| `GENERATE_PREVIEW` | auto | how a `generate` exchange draws the images it wrote (`js/media_preview.py`): kitty Unicode placeholders, sixel over blank rows (placed by `Windows.place_sixels` in after_render), chafa symbols, or off |
| `GENERATE_PREVIEW_ROWS_MAX` | 30 | rows a generate picture takes at most |
| `TOOL_QUIET` | read, fs_search, fetch, browse, … | tools that fold at level 1 |
| `SHELL_QUIET` | cd, ls, cat, … | shell commands counted quiet |
| `SHELL_LIVE_LINES_MAX` | 6 | live tail rows |
| `ARGUMENT_CHARACTERS_MAX` | 40 | cut per other-argument |
| `ARGUMENT_NEWLINE_MARK` | ` ⏎ ` | newline in whole arguments |
| `DISPLAY_ELLIPSIS` | `…` | cut mark |
| `DIFF_HUNK_GAP` | `⋯` | row between hunks |
| `EXCHANGE_RAIL`, `EXCHANGE_MARK_RUNNING/OK/NO/FAILED` | `▌` `…` `✓` `−` `✗` | rail and marks |
| `EXCHANGE_HEADER_STYLE`, `EXCHANGE_ARGUMENT_STYLE` | bold, bold | rich styles |
| `REASONING_DISPLAY` | 0 | see above |
| `MARKDOWN` | on | pretty vs plain answer |
| `MARKDOWN_HARD_BREAKS` | on | single newline breaks |
| `MARKDOWN_INLINE_PADDING` | `""` | inline-code padding |
| `MARKDOWN_HEADING_TWO/THREE/FOUR_STYLE` | underline, bold, italic | heading styles |
| `TABLE_RULE` | `─` | row rule for row-by-row tables |
| `NET_DISPLAY` | 2 | network lines; ≥3 shows call stats in the REPL |
| `TRACE` | on | run line, call stats |
| `KERNEL_VERBOSITY`, `KERNEL_LINES_MAX` | normal, 24 | kernel panel |
| `RESUME_EXCHANGES` | 3 | exchanges redrawn on resume |
| `BANNER` | `***` | the `%G` glyph |
| `MOTD_FILE`, `MOTD_DIR` | unset | startup art (fortune-style file, or a directory of `.ANS` files) |
| `SCROLLBACK_LINES_MAX` | 5000 | scrollback trim |
| `SCREEN_REDRAWS_MAX` | 30 | redraws per second cap (`min_redraw_interval`) |
| `WINDOW_MAX`, `WINDOW_CLOSE` | 100, ended | windows |
| `SPINNER_FRAMES` | `⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏` | status bar throbber |
| `NO_COLOR` (env) | | every colour escape off |

These are read live through `settings.knob` / `fset.setting_value`, so a `/set`
shows from the next draw on. Of these, `turn_settings.py` rows only exist for
`TRACE`, `KERNEL_VERBOSITY` and `KERNEL_LINES_MAX`.

## /fset

`/set` is behaviour; `/fset` is how things look. Its entries are:

- **Fixed:** `THEME`, `HOST_COLOR`, `CODE_STYLE`, `MARK_USER`, `MARK_AGENT`, `MARK_GAP`, `TURN_RULE`, `STATUS_FORMAT` (the status bar in its own %-codes: `screen-and-windows.md`, "Status bar").
- **Colour roles (34):**
  - general: `COLOR_BACKGROUND`, `COLOR_DIM`, `COLOR_ACCENT`, `COLOR_SEPARATOR`, `COLOR_REASONING`;
  - speakers: `COLOR_USER`, `COLOR_USER_MARK`, `COLOR_AGENT`, `COLOR_AGENT_MARK`;
  - states: `COLOR_WARN`, `COLOR_ERROR`, `COLOR_OK`;
  - tools and code: `COLOR_TOOL`, `COLOR_TOOL_OUTPUT`, `COLOR_PANEL`, `COLOR_ADDED`, `COLOR_REMOVED`, `COLOR_CODE`;
  - status bar: `COLOR_STATUS_BACKGROUND`, `COLOR_STATUS_TEXT`, `COLOR_STATUS_ACCENT`;
  - between turns: `COLOR_TURN_RULE`;
  - panes that take the keys (the agents pane): `COLOR_PANE_BG`, empty by default: a hair off `COLOR_BACKGROUND`, else off the background the terminal reports (`js/terminal_background.py`), else `#1c1c24` (`#ebebef` under a light theme, one whose `PALETTE_00` is dark), `status_bar.pane_background`;
  - the board panel at the top of the screen: `COLOR_BOARD_TEXT` (white; empty: the terminal's own) on `COLOR_BOARD_BACKGROUND` (teal; empty: as an empty `COLOR_PANE_BG`), `status_bar.board_style`; its row is the format `BOARD_PANEL_LINE`;
  - the session summary (the box `/stats` and the REPL's exit print, the `-:-` lines a `js -p --debug` run ends with on stderr; `js/session_summary.py`): `COLOR_SUMMARY_FRAME`, `COLOR_SUMMARY_TITLE`, `COLOR_SUMMARY_LABEL`, `COLOR_SUMMARY_VALUE`, `COLOR_SUMMARY_QUIET`, `COLOR_SUMMARY_MONEY`, `COLOR_SUMMARY_GOOD`, `COLOR_SUMMARY_BAD`, `COLOR_SUMMARY_BAR`. Their defaults are `#rrggbb` values, not palette slots, so a theme does not repaint them; `/fset` does.

  `defaults/etc/help/fset.txt` says what each one paints.
- **Palette:** `PALETTE_00` … `PALETTE_98`, the mIRC 99-colour palette, each one a `#rrggbb` sent as 24-bit colour.
- **Formats:** one per `js/messages.py` entry, with the same name (`CALL_STATS`, `STATUS_CLOCK`, `FOLD_HINT_EXPAND`, …). `/fset` with no argument lists them all.
- **Names in either spelling.** `/fset COLOUR_ERROR 05`, an fset file or a theme finds `COLOR_ERROR` (`js/spelling.py`); js prints and saves `COLOR_*`.
- **Seeing all of it at once.** `/demo` (or `js demo [GROUP…] -o FILE`) draws one of everything js shows through the code a chat draws with: the conversation, every tool at each `TOOL_DISPLAY` level in each state, every message, the status bar, windows, the agents pane, the pickers, and every `COLOR_*` entry and palette slot in itself; a `/set` or `/fset` redraws the open window where it stands (`js/demo.py`).

### File format

Each line is `fset NAME value`, parsed like a jsrc line: a JSON string literal stands for the string it spells, and `#` comments and blank lines are skipped. Real lines from `defaults/etc/fset`:

```
fset COLOR_USER_MARK $HOST_COLOR|11
fset PALETTE_04 #FF0000
fset FAILED %C04%G%C $0-
fset STAGE_APPLY_FAILED "%C04%G%C $0\nFallback: `stage $1- all`"
fset SUMMARY_CHAT "%{COLOR_SUMMARY_LABEL}chat     %{COLOR_SUMMARY_QUIET}:%{COLOR_SUMMARY_VALUE} $0-"
```

### The session summary's formats

Every glyph, word and line of the summary is an entry (`js/messages.py`, coloured in `defaults/etc/fset`):

- frame: `SUMMARY_TOP` (`┌──────[ js session ]──…- -   -`), `SUMMARY_DIVIDER` (`├──────[ models ]…`), `SUMMARY_BOTTOM`, `SUMMARY_EDGE` (the solid left edge, `│`) and `SUMMARY_EDGE_FADE` (`| : :`, the edges of the last lines, one word each); `SUMMARY_LINE` puts an edge before each line (`$0 $1-`).
- lines: `SUMMARY_CHAT`, `SUMMARY_RESUME`, `SUMMARY_WALL`, `SUMMARY_TOOLS`, `SUMMARY_SUBAGENTS` (only when subagents ran), `SUMMARY_MODEL` (one per model: name, tag, padding, cost, the bar's filled and unfilled cells, then reqs, input, cache reads and output), `SUMMARY_TOTAL` or, with no priced model, `SUMMARY_TOTAL_NO_PRICE`.
- words: `SUMMARY_TAG_SUBAGENTS`, `SUMMARY_TAG_LOCAL`, `SUMMARY_NO_PRICE` (`—`), `SUMMARY_PARTLY_PRICED` (`$0+`), `SUMMARY_UNPRICED`.
- counts, each an entry for one and one for many so `1 call` and `2 calls` both read right: `SUMMARY_CALLS_ONE`/`_MANY`, `SUMMARY_RUNS_*`, `SUMMARY_REQS_*`, `SUMMARY_ROWS_*`, `RUN_TOOL_CALLS_*`, `RUN_CALLS_*`, `RUN_MODELS_*`; `$0-` is the count.
- the cost bar: `SUMMARY_BAR` is the empty bar, its length the bar's width; `SUMMARY_BAR_FILL` a filled cell and `SUMMARY_BAR_HALF` the cell more than half full. A row is filled in proportion to the priciest row's cost.
- `js -p --debug` (a plain `-p` run; not `--commit` or another mode that runs through it): `RUN_PREFIX` (`-:-`), `RUN_DONE`, `RUN_DONE_PARTLY_PRICED`, `RUN_DONE_NO_PRICE` and `RUN_DONE_MODEL`.

### Codes in a format

- **Holes.** `$0` … `$9` are the message's `{field}`s, numbered in the order the template first uses them. `$N-` runs from word N to the end, and `$*` is the whole line. Every field except the last is one word.
- **Colour.** `%Cnn` draws what follows in palette slot nn. `%{NAME}` draws it in colour entry NAME, a role (`%{COLOR_DIM}`), `HOST_COLOR` or a `PALETTE_nn`, and `%{*NAME}` in it and bold, read each time the format is drawn, so a `/fset` of the role shows on the next draw; a name that is no colour entry is refused. `%C` goes back to the terminal's own colour.
- **Banner glyph.** `%G` is the `BANNER` setting.
- **Literals.** `%%` and `$$` are a literal `%` and `$`.
- **Validation.** Setting a format checks it: a stray code, a slot above 98, or a hole the message never passes is refused. Rendering never raises.
- **Defaults.** A format nobody set falls back to its `Message.default_format()`. For example, `RUN_LINE` is `%G run  $0-`.

### Colour values

- **Forms:** a colour is `#rrggbb`, a two-digit slot, or `$NAME` of another colour entry. `a|b` takes the first part that resolves. Empty means the terminal's own colour. References resolve at most 8 levels deep (`fset.hex_for`).
- **The stock roles are palette slots,** so a theme recolours them at once; the `COLOR_SUMMARY_*` roles are the exception (`#rrggbb`). Examples: `COLOR_DIM 14`, `COLOR_REASONING 94`, `COLOR_SEPARATOR 93`, `COLOR_TOOL 10`, `COLOR_ACCENT 12`, `COLOR_CODE 06`, `COLOR_PANEL ""`.

### Layers (`fset.lookup`), highest first

1. Operator overrides: the `look` tab's /fset keys of every settings.json and the `fset` lines of every jsrc (home, project chain, `.local`), plus whatever is typed at `/fset`. `/save` writes them to `paths.save_settings_file()`: the home settings.json, or under an `.isolate` border that layer's.
2. The active theme, which covers palette slots only.
3. The defaults file: `~/.js/etc/fset` if it exists, else `defaults/etc/fset`. The home file replaces the stock one whole; the two are not merged. A zero-byte file still counts as present.
4. The message's own default format.

A project `.js/` cannot replace the `fset` file or the themes. A project settings.json (or jsrc) can still set entries.

## Themes

- **What a theme is:** a file of palette lines and nothing else (comments and blank lines are allowed). This is `defaults/etc/themes/claude`:

  ```
  # claude: Claude Code's default dark theme.
  fset PALETTE_03 #4eba65
  fset PALETTE_04 #ff6b80
  fset PALETTE_14 #999999
  fset PALETTE_94 #999999
  ```

  Any other kind of line is refused (`fset.theme_error`).
- **Stock themes:** `bitchx`, `claude`, `crush`, `github`, `paper`, `splash3`, all in `defaults/etc/themes/`.
- **Choosing one:** `/fset THEME paper`, or `"THEME": "paper"` in the `look` tab of a settings.json. There is no `/set THEME`. No theme is set by default.
- **Where js looks** (`fset.theme_path` → `paths.find("themes/<name>")`): `~/.js/etc/themes/<name>` wins over `defaults/etc/themes/<name>`. A name containing `/`, or one that is `.` or `..`, is refused. The theme list is the union of both directories.
- **A missing theme:** when a jsrc names a theme that does not exist, startup prints `unknown theme 'x'; searched …`; a settings.json that names one is left out whole, with one line naming the file and line.
- **An empty file** at `~/.js/etc/themes/<name>` shadows the stock theme of that name and leaves the default palette in place.
- **The cache.** A parsed theme is cached per path. To see an edit to the theme file, run `/fset THEME <name>` again.

## Recipes

```
/fset COLOR_DIM 15
/fset PALETTE_14 #b0b0b0
/fset THEME paper
/fset CALL_STATS
/fset -CALL_STATS
/set TOOL_DISPLAY 2
/set REASONING_DISPLAY 0
/set NET_DISPLAY 3
/save
```
