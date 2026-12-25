# Commands, completion, keys, ex line, paste

## How a slash command is dispatched

- **The table** is `commands.COMMANDS` (`js/commands.py`), one row per command for the shell (`js NAME`) and the REPL (`/NAME`). `js --help`, `/help` and both completions read it. A row is `Command(usage, doc, group, shell=None, repl=None, why=None, complete=None, turn_state=False, stands_alone=False, in_window=False)`.
  - `doc` is a `msgs.Message` (`CMD_*` or `COMMAND_*` in `js/messages.py`); `group` is its heading in /help.
  - `shell` is the module under js whose `main(argv)` the shell runs. With no `repl`, the REPL runs the same `main`, in a child process (`repl_shell_commands.run`, `js.repl_child`): a `command` job that `/jobs` lists and `/cancel ID` stops; a line of a `/load` file waits for it and stops the file when it fails. With `of_chat` (bench, commit, expand, models, agents) the child gets the window's chat on its stdin (`config.OpenChat`: route, key, live settings, presets, jail). `/new` and `/quit` stop these jobs and name them; the child stops itself and what it started when its stdin ends, so a closed window or a killed REPL leaves none running.
  - `repl` is `"module._function"`, resolved when the command runs. The function is `(arg, state, cfg)`, runs on the event loop and returns an error (`str` or `msgs.…said(...)`) or `None`. It prints with `msgs.say`. Anything slow it returns as a coroutine that gives the error or `None` once it is over. A row with both runs `shell` when a word of the line is an option (`/demo --theme x`, `/auth login --help`).
  - `why` is the one line the other side prints for a command only one side can run.
  - `complete` names where Tab completion of the arguments comes from: `set`, `fset`, `events`, `path`, `demo`, `agents`, `models` or `None`.
  - `turn_state=True` means the command clears, rotates or compacts `state.messages`, so it is refused while a turn runs (`repl_commands.waits_for_turn`; `/compact auto on|off` only sets a setting and goes through).
  - `stands_alone=True` means it can run with `state=None`, for example as an `on` handler outside the REPL (`repl_commands.standalone`).
  - `in_window=True` means the command acts on the chat of the window it is typed in: there it is called as `(arg, state, cfg, window)`.
- **`repl_commands.handle_command(line, state, cfg)`**:
  1. A quit word (`exit`, `quit`, `:q`, written without a slash) sets `state.running = False`.
  2. A line that does not start with `/`, or is `/skill <name> …`, returns False, so the line becomes a turn.
  3. Otherwise `run_command` runs it; a slow command's coroutine is returned, for `Turns.run_command`. `jsrc_line.split_command` strips one `/` and lowercases the verb. The command table is checked first, then aliases.
  4. If nothing handled it and the first word looks like a command (`/[A-Za-z][A-Za-z0-9_-]*`) but is not a markdown command, js prints "Unknown command" and does not send the line.
- **One dispatcher for every source.** The same path runs typed lines, jsrc lines at startup (`run_rc_commands`), `/load` files, `on` handlers (`repl._event_dispatcher`) and ex-line commands.
- **The order of precedence** is: `/skill <name>`, then table commands, then aliases, then markdown commands. A markdown command that has the name of a table command can never run, and /help hides it. An alias cannot take a command's name.
- **Echo.** A line the table takes is not echoed into the scrollback (`repl._echoes`). Prose, `/skill` and markdown commands are echoed.

## The REPL's own commands

| Command | Usage | What it does | Implementation |
|---|---|---|---|
| `/help` | `help [COMMAND \| set\|fset NAME \| on \| window]` | lists commands, aliases, markdown commands, `@path`, `exit`; a command's name prints its help, `set NAME`/`fset NAME` that entry's, `on` what `on ^EVENT` keeps back | `repl_commands._cmd_help` |
| `/set` | `set [key [value]]`, `set -KEY` | bare: every effective value; one word: a setting, group or wildcard (`*_FILE`); two: set; `-KEY`: back to the session-start value | `repl_settings_commands.cmd_set` → `setcmd.set_command` |
| `/debug` | `debug [on\|off]` | shows everything (every call whole, the reasoning, every request), or the calm look again: `/set DEBUG` | `repl_settings_commands._cmd_debug` |
| `/fset` | `fset [name [value]]`, `fset -NAME` | list, show (wildcards), set, clear an fset entry | `repl_settings_commands._cmd_fset` → `setcmd.fset_command` |
| `/save` | `save`, `save server` | writes into `paths.save_settings_file()` (the home settings.json; under `.isolate`, the border layer's) only what changed this session: settings, model, fset entries; new `on`/`alias` lines into that layer's jsrc. `server` writes the model settings into the saved login | `repl_settings_commands._cmd_save` |
| `/load` | `load <file>` | runs each line through the table; the first error stops; depth 16; cycles refused | `repl_commands._cmd_load` |
| `/on` | `on [[^]event ["pattern"] command]` | list or register event hooks; `^` keeps back what js prints for the event (`events.DEFAULT_OUTPUT`); a pattern is held against the event's text and only the best fit runs; the command may be a `{ }` block | `repl_hook_commands._cmd_on` → `setcmd.on_command` |
| `/echo` | `echo [text]` | print a line the model does not see; one in the jsrc shows with the opening lines | `repl_hook_commands._cmd_echo` |
| `/xecho` | `xecho [-b] [-w WINDOW \| -v \| -a] [-e SECONDS] [--] [text]` | the same with ircII's flags: banner, that window, the one on screen, every window, gone after SECONDS; an unknown flag is text | `repl_hook_commands._cmd_xecho` |
| `/say` | `say TEXT` | send TEXT as the user's message to the chat of the window it is typed in; from an `on` handler or the jsrc to the main chat, shown when a turn takes it and never given back to the input line. `js say` in a shell is the board's | `repl_session_commands.cmd_say`, `Turns.say` |
| `/alias` | `alias [name [command]]`, `alias -name` | list, show, define or remove. `$*` is the arguments (appended when absent); the body's `$NAME`s expand at run time; nesting is limited to 16 | `repl_commands._cmd_alias` |
| `/model` | `model [[provider/]name \| list [N] \| refresh]` | switch the focused chat through the saved-login gate, or to a model role by its name; bare opens the picker in any window; `list` the provider's models (default 50); `refresh` force-refreshes the models.dev catalog; both the same in every window | `repl_window_commands.window_model`, `repl_model_commands._cmd_model` |
| `/new` | `new` | claims a new chat of the same kind and re-execs js into it; an unsaved session is only cleared | `repl_session_commands._cmd_new` |
| `/sessions` | `sessions [WORD... \| search [WORD...] \| show NAME \| rename NAME TITLE]` | the saved chats, as `js sessions`; `search` is the session picker, and choosing one re-execs js there (`repl.exec_session`) | `repl_session_commands.cmd_sessions` |
| `/name` | `name [title]` | set or print the session title | `repl_session_commands._cmd_name` |
| `/stats` | `stats` | this run's summary box, then the chat's tokens and cost, total and per model, then the message count in context; outside the REPL the cost alone | `repl_session_commands._cmd_stats` |
| `/copy` | `copy [N]` | Nth-last answer to the clipboard: `COPY_COMMAND`, else `wl-copy` (Wayland), else `xclip` (X11), else the terminal (OSC 52) | `repl_session_commands._cmd_copy` |
| `/view` | `view [N]` | Nth-last answer in a temporary file under the home's `tmp/`, opened in the editor (`exline.editor_argv`) with the screen suspended; nothing is sent or saved, the file is removed after | `repl_session_commands._cmd_view` |
| `/compact` | `compact [-m model] [focus] \| auto on\|off` | compact the focused idle chat (workers need a saved chat); the focus text `up to here` forces it; `auto on\|off` sets `COMPACTION_AUTO`, in any window and mid-turn | `repl_session_commands._cmd_compact`, `SubagentWindow.compact` |
| `/quit` | `quit [note]` | quit; a note is appended to the last user message for the next launch | `repl_session_commands._cmd_quit` |
| `/tools` | `tools [session ENTRY... \| show NAME \| edit NAME \| reset \| rules]` | bare: the verbs and the model's tools now; `session` changes this chat's tools with agent.yaml's entries (`NAME`, `NAME:lazy`, `NAME:ban`, globs, `tag:NAME`, commas and/or spaces), applied in order over the tools now, a later entry winning (`*:ban, shell` keeps only shell), printing what was removed, added and made lazy, journaled and told to the model; `show` what the model is sent for a tool; `edit` the home copy of its description; `reset` the agent's own set; `rules` each tool's state and the rule that decided it | `repl_agent_commands._cmd_tools` |
| `/skill` | `skill [name [request]]` | bare opens the skill picker, where Enter sets `SKILLS_DISABLED`; with a name, typed at the prompt, it becomes a turn | `repl_agent_commands._cmd_skill` |
| `/jobs` | `jobs [op [handle [text]]]` | supervisor jobs, then the main agent's subagent tree; or an action on a subagent by handle (`stop pause resume restart send open new`); bare `open` gives the agents pane the focus | `repl_job_commands._cmd_jobs` |
| `/cancel` | `cancel [id \| queued]` | cancel job `id`, or the background task of that handle; bare cancels the active turn's jobs; `queued` drops the queued prompts and steering lines and leaves the turn running (`Turns.drop`) | `repl_job_commands._cmd_cancel` |
| `/window` | `window [op [arg]]...` | ircII window ops, chained; bare is `list` | `repl_window_commands._cmd_window` |
| `/agent` | `agent [NAME \| prompt]` | bare: the agent of the window you are in; NAME: the chat in that window goes on with NAME, refused while a turn runs there (an empty window: the next line starts one; a benchmark agent: its suite, in a window of its own); `prompt`: the system prompt of the window's chat | `repl_window_commands._cmd_agent` |
| `/fold` | `fold [open\|close]` | bare: `fold_all` on the current window; `open` unfolds every block, `close` folds them all | `repl_window_commands._cmd_fold` |
| `/demo` | `demo [group]...` | the demo window: one of everything js draws; with no screen, printed | `repl_window_commands._cmd_demo` |
| `/cd` | `cd [dir]` | print or change the working directory (under `-C`, only to a bound directory); records a workspace mark | `repl_workspace_commands._cmd_cd` |
| `/jail` | `jail add <path>[:ro\|:rw] \| drop <path>` | under `-C` only: bind a path into the jail, or remove a `/jail add` bind | `repl_workspace_commands._cmd_jail` |
| `/exec` | `exec <command>` | run a shell command (`EXEC_TIMEOUT`, `EXEC_OUTPUT_MAX`); its stdout is queued for the next user message. Typed, it is killed when js ends or its window is killed. As an `on` handler it gets the event JSON on stdin; under `tool_call`, exit 2 refuses the call and exit 3 rewrites its arguments | `repl_hook_commands._cmd_exec` |

Flags on the rows:
- `turn_state`: new, sessions (only `search`), compact (but not `compact auto`), cd. `/jail` is not one: `/jail drop` itself refuses while a turn runs, `/jail add` does not.
- `stands_alone`: echo, exec, name, stats, xecho.
- `in_window`: model, stats, copy, view, compact, say.
- `takes_text`: say. All after it is text, so a word that starts with `-` does not send it to the shell's code.
- `/cancel`, `/window` and bare `/jobs open` print "… is unavailable outside the REPL." when there is no screen.

Lines handled outside the table:
- bare `exit`, `quit`, `:q`;
- `/skill <name> …`;
- markdown commands.

### Adding a command

1. Write `def _cmd_x(arg: str, state: ReplState, cfg: Config) -> str | None` in the right `js/repl_<area>_commands.py`.
2. Add `CMD_X = Message("…")` beside the other `CMD_*` entries in `js/messages.py`.
3. Add `"x": Command("x [arg]", msgs.CMD_X, msgs.HELP_GROUP_…, repl="repl_<area>_commands._cmd_x", why=msgs.WHY_REPL)` to `commands.COMMANDS`. A command that also makes sense in a shell gets a module with `parser()` and `main(argv)`, named by `shell`, and mostly needs no `repl`.
4. Completion and both helps pick it up on their own.

A command that changes `state.messages` must be `turn_state=True`.

## Markdown commands (`etc/commands/NAME.md`)

- **What they are:** `/NAME args` sends the file body, with its arguments filled in, as the user message.
- **Where js looks:** home `etc/commands/` (unless an `.isolate` border hides the home), then each project chain `.js/etc/commands/` from the root down. The nearest layer wins.
- **Which files count:** the stem must match `^[A-Za-z0-9][A-Za-z0-9_.-]*$`. Names are case-sensitive.
- **Frontmatter:** optional, YAML between `---` lines. Only `description` is read; without it, /help shows the body's first non-blank line, cut to 60 characters.
- **Placeholders:** `$1`, `$2`…, `$@`/`$ARGUMENTS` (the raw argument text), `${N:-default}`, `${@:-default}`, `${@:N}`, `${@:N:L}`, and `$$` for a literal `$`. Substitution is a single pass. Arguments split the way a shell splits them.
- **When it expands:** when the turn starts (`repl._expand_skill_line`), so a steered `/cmd` line expands too. Discovery uses `Path.cwd()`, so `/cd` changes which commands exist.

## Tab completion (`js/replcomplete.py`)

- **Wiring:** `JsCompleter` is built in `Repl.__post_init__`. `build_app` gives it to the input `Buffer` with `complete_while_typing=False`, so nothing pops up until Tab.
  - The first Tab runs `start_completion(insert_common_part=True)`; each later Tab runs `complete_next()`.
  - The menu is a `MultiColumnCompletionsMenu` floating at the cursor.
- **What it completes.** Matching is by prefix only, never fuzzy. The token is the run of non-space characters before the cursor.
  1. **First word:** table verbs, aliases and markdown commands. A word typed without its `/` gets one (`comp` → `/compact`).
  2. **Any later token containing `/` or starting with `@`:** filesystem paths. This is checked before the command's own source, but for `agents` and `models`.
  3. **First word not a command:** the line is prose, so the token is spell-checked with `hunspell -a -d $SPELLCHECK_LANGUAGE`. That gives nothing if hunspell is missing.
  4. **Otherwise, by the command's `complete` source:**
     - `set`: setting keys and `-KEY`, then the key's choices, where it has any (`js/setting_choices.py`).
     - `fset`: entry names, then the entry's choices (`CODE_STYLE`, `THEME`).
     - `agents` (`/agent`), `models` (`/model`): the names the shell completion of js finds (`js/complete_values.py`).
     - `events`: `events.CANONICAL_EVENT_NAMES`.
     - `path`: the filesystem.
- **Skill names do not complete,** because `/skill` has `complete=None`.

## Key bindings (`js/keys.py` + `screen.build_app`)

`Action(name, context, keys, doc)`, where context is `screen`, `input` or `ex`.
Defaults:

| Key | Action | Notes |
|---|---|---|
| `enter` | `submit` (input) | filter `has_focus(input) & ~vi_mode`: in vi mode Enter is a newline; send with `:x` / `:wq` |
| `c-r` | `history_search` | reverse incremental search over input history; again = older match |
| `:` | `ex_open` | vi normal mode only |
| `enter` / `escape` | `ex_run` / `ex_cancel` (ex) | |
| `c-c` | `interrupt` | cancel turn, its unsent lines back in the input; else clear a line with text (idle only; the history keeps it) and arm exit; empty line, or the turn already cancelling, twice within `EXIT_ARM_TIMEOUT` quits; quitting while a cancelled turn still waits on a tool that cannot be interrupted quits without waiting, and the process exit ends the tool |
| `escape` | `cancel_turn` (input) | closes an open completion menu; else stops the running tool, or the turn when none runs or a tool was stopped within `EXIT_ARM_TIMEOUT`; with no turn, the hint row says so (emacs mode). Not while searching or in vi insert. Eager when no key was read with it, so a lone Esc acts after `ttimeoutlen` (0.05 s) and Alt keys still work |
| `c-d` | `eof` | empty line quits; mid-line deletes; at end of non-empty line arms then quits |
| `c-z` | `suspend` | |
| `c-o` | `fold_toggle` | unfold or fold the one marked block (reasoning, a folded tool row or a long result) in the current window |
| `escape up` / `escape down` | `fold_previous` / `fold_next` | move the fold mark to the block above / below it on screen |
| `escape o` | `fold_all` | unfold every block that folds in the current window, or fold them all when none is folded |
| `c-l` | `redraw` | `renderer.clear()` |
| `pageup` / `pagedown` | `scroll_up` / `scroll_down` | the current window, by its height − 2; the wheel scrolls the window it is over by 3 rows |
| `escape pageup` / `escape pagedown` | `scroll_half_up` / `scroll_half_down` | half of that |
| `c-up` / `c-down` | `scroll_line_up` / `scroll_line_down` | one row |
| `escape home` | `scroll_reply` | the top of the last reply at the top of the window; one that fits on the last page stays there |
| `tab` | `complete` | |
| `c-w 1`…`c-w 9` | `window_1`…`window_9` | show window N |
| `c-w w` / `c-w c-w` | `window_focus_next` | focus the next visible pane in screen order, wrapping to the top |
| `c-w n` `p` `b` `h` `k` | `window_next` `window_previous` `window_back` `window_hide` `window_kill` | next and previous cycle by number, including hidden windows |

Some bindings sit outside the keymap. They are merged after the screen's own, so they win a shared key:
- `Keys.BracketedPaste` (`pastes.key_bindings`);
- the `PASTE_IMAGE_KEY` key (stock `c-v`, emacs or vi insert mode), re-read on every keypress so a `/set` takes effect at once (`clipimage.key_bindings`).

**To add an action**, add an `Action` row to `keys.ACTIONS` and a `Handler(fn, filter, eager)` to the `handlers` dict in `screen.build_app`. `bind_actions` raises `KeyError` for an action that has no handler.

### The keybindings file

- **Path:** the `KEYBINDS_FILE` setting, else `~/.js/etc/keybindings` (`paths.keybindings_file()`).
- **When it is read:** once, in `start_repl`, before the screen is built. Errors show in the startup banner as `path:line: error`; a bad line is skipped and the rest still applies.
- **Grammar:** jsrc grammar. The leading `/` is optional, `#` starts a comment, and a lone `#` as the first word is the `#` key.

```
bind c-f history_search      # add c-f to history_search
bind escape r redraw         # Alt-R
unbind c-z                   # remove from every action
```

- **`bind KEY... ACTION`** adds the sequence to ACTION and removes it from every action in an overlapping context: the same context, or either one is `screen`. So binding a screen action takes the key away from input and ex actions too.
- **Key names** are prompt_toolkit `Keys` values (`c-x`, `escape`, `pageup`, `f5`, …) or a single character, plus `space`. The `<…>` pseudo-keys cannot be bound.

`control_sequences.py` is not involved in any of this. It strips escape sequences from model and tool output.

## The vi ex line (`js/exline.py`)

`EDITING_MODE vi` (stock `emacs`) makes the input multi-line. `:` in normal mode
opens the ex line. Its verbs:

| Verb | What it does |
|---|---|
| `:w [file]` | write the buffer and keep it. Without a file it goes to `~/.js/var/lib/notes/buffer.txt` |
| `:x` | send |
| `:wq` | write, then send |
| `:q [note]` | `/quit` |
| `:e [file]` | edit the buffer in the editor; it comes back unsent; a nonzero exit keeps the old buffer |
| `:r file` | insert a file |
| `:n [text]` | append a timestamped note to `~/.js/var/lib/notes/notes.txt`; bare opens the notes file in the editor |

The editor (`exline.editor_argv`) is `EDITOR_PROGRAM`, else `$VISUAL`, else
`$EDITOR`, else the first of nvim, vim, vi, nano on PATH; a named editor that
is not executable, or no editor at all, is an error before anything runs.

Any other verb:
- if it is a table command or alias, it is dispatched (`:set MODEL x`);
- if it is a program on PATH, that program runs on the buffer (`:nvim`);
- otherwise `EX_UNKNOWN`.

`!` forms (`:q!`, `:w!` …) map to the plain verb.

## Paste and images at the prompt

A large paste and a clipboard image are each one *part* of the input line (`js/pastes.py`): one private-use character in the buffer, which `pastes.PartLabels` draws as its label. One Backspace deletes a part whole, and a typed or quoted label is only text. Parts live for the whole process, so a line recalled from history still holds them. `pastes.parts` is the one reader; `expand` puts pastes back, `shown` puts labels in.

- **Large pastes:** the terminal's bracketed paste reaches js as `Keys.BracketedPaste`.
  - In the input buffer, a paste longer than `PASTE_COLLAPSE_LINES` (10) lines or `PASTE_COLLAPSE_CHARS` (1000) characters becomes a part, drawn `[paste #N +X lines]` or `[paste #N X chars]`. A limit of 0 means no limit.
  - `screen.submit` calls `pastes.expand`, so the model gets the full text.
  - The ex line and the search field always get the raw text.
  - A terminal that does not send bracketed paste delivers a paste as keystrokes: every newline in it then acts as Enter.
- **Clipboard image** (`js/clipimage.py`): `PASTE_IMAGE_KEY` (stock `c-v`) reads the clipboard and inserts a part, drawn `[image #N]`.
  - The command is `PASTE_IMAGE_COMMAND` if set; otherwise the first available of `PASTE_IMAGE_BACKENDS` (`wayland` → `wl-paste --type image/png`, `x11` → `xclip …`, `kitty` → `kitten clipboard -g`, which works over ssh).
  - The read times out after `PASTE_IMAGE_TIMEOUT` (5 s).
  - On submit, `attach.split_repl_attachments` makes each image part an attachment and leaves its label in the text.
  - Failures print one line (`CLIPBOARD_NONE`, `CLIPBOARD_TOOL_MISSING`, `CLIPBOARD_NO_IMAGE`).
- **`@path` attachments:** `@file` or `@"path with spaces.png"` in a line attaches that file. A bare `@word` that names no file stays in the text.

## History

`prompt_history.PromptHistory` keeps every submitted line in one JSONL file
(`HISTORY_FILE`, unset = `~/.js/var/sessions/history.jsonl`) shared by all js
processes:
- js loads the newest `HISTORY_SIZE` (10000) entries;
- `HISTORY_ORDER cwd` puts this directory's lines first when you browse with Up;
- a collapsed paste is written out whole.
