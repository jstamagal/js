# Commands, completion, keys, ex line, paste

## How a slash command is dispatched

- **The row type** is `repl_state.Command(run, usage, doc, complete=None, turn_state=False, stands_alone=False)`.
  - `run(arg, state, cfg)` returns an error (`str` or `msgs.…said(...)`) or `None`. It prints with `msgs.say`.
  - `doc` is a `msgs.Message` (`CMD_*` in `js/messages.py`).
  - `complete` names where Tab completion of the arguments comes from: `set`, `fset`, `keys`, `names`, `events`, `path` or `None`.
  - `turn_state=True` means the command clears, rotates or compacts `state.messages`, so it is refused while a turn runs.
  - `stands_alone=True` means it can run with `state=None`, for example as an `on` handler outside the REPL (`repl_commands.standalone`).
- **The table.** Each `js/repl_<area>_commands.py` exports `COMMANDS`. `repl_commands._ROWS` merges them with `help`, `load`/`source` and `alias`. `repl_commands.HELP_GROUPS` sorts the verbs under /help's plain headings (settings, model, this chat, agent and tools, subagents and windows, directories), each group listed alphabetically; `repl_commands.COMMANDS` is `_ROWS` in that order, and a row no group names is listed under "Other commands". A group verb with no row raises `KeyError` at import. Each verb has its own /help row, `/source` included.
- **`repl_commands.handle_command(line, state, cfg)`**:
  1. A quit word (`exit`, `quit`, `:q`, written without a slash) sets `state.running = False`.
  2. A line that does not start with `/`, or is `/skill <name> …`, returns False, so the line becomes a turn.
  3. Otherwise `run_command` runs under `LIVE_STATE_LOCK`. `jsrc_line.split_command` strips one `/` and lowercases the verb. The command table is checked first, then aliases.
  4. If nothing handled it and the first word looks like a command (`/[A-Za-z][A-Za-z0-9_-]*`) but is not a markdown command, js prints "Invalid command" and does not send the line.
- **One dispatcher for every source.** The same path runs typed lines, jsrc lines at startup (`run_rc_commands`), `/load` files, `on` handlers (`repl._event_dispatcher`) and ex-line commands.
- **The order of precedence** is: `/skill <name>`, then table commands, then aliases, then markdown commands. A markdown command that has the name of a table command can never run, and /help hides it. An alias cannot take a command's name.
- **Echo.** A line the table takes is not echoed into the scrollback (`repl._echoes`). Prose, `/skill` and markdown commands are echoed.

## Every command

| Command | Usage | What it does | Implementation |
|---|---|---|---|
| `/help` | `help [set NAME]`, also `help fset NAME` | lists commands, aliases, markdown commands, `@path`, `exit`; `set NAME`/`fset NAME` print that entry's help | `repl_commands._cmd_help` |
| `/set` | `set [key [value]]`, `set -KEY` | bare: every effective value; one word: a setting, group or wildcard (`*_FILE`); two: set; `-KEY`: back to the session-start value | `repl_settings_commands.cmd_set` → `setcmd.set_command` |
| `/fset` | `fset [name [value]]`, `fset -NAME` | list, show (wildcards), set, clear an fset entry | `repl_settings_commands._cmd_fset` → `setcmd.fset_command` |
| `/show` | `show [key]` | the bare-`/set` view, optionally narrowed | `repl_settings_commands._cmd_show` |
| `/save` | `save`, `save server` | writes into `paths.save_settings_file()` (the home settings.json; under `.isolate`, the border layer's) only what changed this session: settings, model, fset entries; new `on`/`alias` lines into that layer's jsrc. `server` writes the model settings into the saved login | `repl_settings_commands._cmd_save` |
| `/load`, `/source` | `load <file>`, `source <file>` | runs each line through the table; the first error stops; depth 16; cycles refused | `repl_commands._cmd_load` |
| `/on` | `on [[^]event command]` | list or register event hooks (`^` suppresses) | `repl_hook_commands._cmd_on` → `setcmd.on_command` |
| `/alias` | `alias [name [command]]`, `alias -name` | list, show, define or remove. `$*` is the arguments (appended when absent); the body's `$NAME`s expand at run time; nesting is limited to 16 | `repl_commands._cmd_alias` |
| `/model` | `model [name]` | switch the focused chat through the saved-login gate; bare shows a worker's model or opens the picker in main | `repl_window_commands.window_model` |
| `/pick-model` | `pick-model` | the model picker | `repl_model_commands` (lambda) |
| `/provider` | `provider [id]` | show or switch the provider | `repl_model_commands._cmd_provider` |
| `/baseurl` | `baseurl [url]` | the session base URL; bare clears it | `repl_model_commands._cmd_baseurl` |
| `/apikey` | `apikey [key]` | the session API key; bare clears it | `repl_model_commands._cmd_apikey` |
| `/login` | `login <name> [apikey] [baseurl] [provider]` | load a saved login, or save one and switch to it | `repl_model_commands._cmd_login` |
| `/logout` | `logout` | clears provider id, URL, key and headers for the session | `repl_model_commands._cmd_logout` |
| `/models` | `models [limit]` | the provider's models (default 50) | `repl_model_commands._cmd_models` |
| `/refresh-model-catalog` | | force-refresh the models.dev catalog | `repl_model_commands._cmd_refresh_model_catalog` |
| `/reset` | `reset` | clears messages in memory, forgets task jobs, marks `session_reset` | `repl_session_commands._cmd_reset` |
| `/wipe` | `wipe` | claims a new chat of the same kind and re-execs js into it | `repl_session_commands._cmd_wipe` |
| `/session` | `session [query]` | session picker; choosing one re-execs js there (`repl.exec_session`) | `repl_session_commands._cmd_session` |
| `/name` | `name [title]` | set or print the session title | `repl_session_commands._cmd_name` |
| `/turns` | `turns` | message count in context | `repl_session_commands` (lambda) |
| `/cost` | `cost` | session tokens and cost, total and per model | `repl_session_commands._cmd_cost` |
| `/copy` | `copy [N]` | Nth-last answer to the clipboard: `COPY_COMMAND`, else `wl-copy` (Wayland), else `xclip` (X11) | `repl_session_commands._cmd_copy` |
| `/view` | `view [N]` | Nth-last answer in a temporary file under the home's `tmp/`, opened in the editor (`exline.editor_argv`) with the screen suspended; nothing is sent or saved, the file is removed after | `repl_session_commands._cmd_view` |
| `/compact` | `compact [-m model] [focus]` | compact the focused idle chat (workers need a saved chat); the focus text `up to here` forces it | `repl_session_commands._cmd_compact`, `compact_window` |
| `/compact-auto` | `compact-auto on\|off` | sets `COMPACTION_AUTO` | `repl_settings_commands._cmd_compact_auto` |
| `/quit` | `quit [note]` | quit; a note is appended to the last user message for the next launch | `repl_session_commands._cmd_quit` |
| `/persona` | `persona` | the system prompt (first 2048 characters) | `repl_agent_commands._cmd_persona` |
| `/tools` | `tools [session ENTRY... \| show NAME \| edit NAME \| reset \| rules]` | bare: the verbs and the model's tools now; `session` changes this chat's tools with agent.yaml's entries (`NAME`, `NAME:lazy`, `NAME:ban`, globs, `tag:NAME`, commas and/or spaces), applied in order over the tools now, a later entry winning (`*:ban, shell` keeps only shell), printing what was removed, added and made lazy, journaled and told to the model; `show` what the model is sent for a tool; `edit` the home copy of its description; `reset` the agent's own set; `rules` each tool's state and the rule that decided it | `repl_agent_commands._cmd_tools` |
| `/skill` | `skill [name [request]]` | bare lists skills; with a name, typed at the prompt, it becomes a turn | `repl_agent_commands._cmd_skill` |
| `/skills` | `skills` | skill picker; Enter sets `SKILLS_DISABLED` | `repl_agent_commands._cmd_skills` |
| `/jobs` | `jobs` | supervisor jobs plus the main agent's task handles | `repl_job_commands._cmd_jobs` |
| `/cancel` | `cancel [id]` | cancel job `id`; bare cancels the active turn's jobs | `repl_job_commands._cmd_cancel` |
| `/flush` | `flush` | drop queued lines. The real work is in `repl._on_line`; the row only prints "No queued prompts." | `repl_job_commands` + `repl.py` |
| `/window` | `window [op [arg]]...` | ircII window ops, chained; bare is `list` | `repl_window_commands._cmd_window` |
| `/agent` | `agent [NAME]` | bare: the agent of the window you are in; NAME: that window goes on in a new conversation with NAME (window 1: a new chat, js started again with the run's options) | `repl_window_commands._cmd_agent` |
| `/agents` | `agents [op [handle [text]]]` | the agents pane, or an action on a subagent by handle | `repl_job_commands._cmd_agents` |
| `/demo` | `demo [group]...` | the demo window: one of everything js draws; with no screen, printed | `repl_window_commands._cmd_demo` |
| `/cd` | `cd [dir]` | print or change the working directory (under `-C`, only to a bound directory); records a workspace mark | `repl_workspace_commands._cmd_cd` |
| `/add` | `add <path>[:rw]` | under `-C` only: bind a path into the jail | `repl_workspace_commands._cmd_add` |
| `/drop` | `drop <path>` | under `-C` only: remove an `/add` bind | `repl_workspace_commands._cmd_drop` |
| `/exec` | `exec <command>` | run a shell command (`EXEC_TIMEOUT`, `EXEC_OUTPUT_MAX`); its stdout is queued for the next user message. As an `on` handler it gets the event JSON on stdin; under `tool_call`, exit 2 refuses the call and exit 3 rewrites its arguments | `repl_hook_commands._cmd_exec` |

Flags on the rows:
- `turn_state`: reset, wipe, session, compact, cd, drop.
- `stands_alone`: exec, flush, cost, name, refresh-model-catalog.
- `/jobs`, `/cancel` and `/window` print "… is unavailable outside the REPL." when there is no screen.

Lines handled outside the table:
- bare `exit`, `quit`, `:q`;
- `/flush` and `/cancel queued` typed in window 1;
- `/skill <name> …`;
- markdown commands.

### Adding a command

1. Write `def _cmd_x(arg: str, state: ReplState, cfg: Config) -> str | None` in the right `js/repl_<area>_commands.py`.
2. Add `CMD_X = Message("…")` beside the other `CMD_*` entries in `js/messages.py`.
3. Add `"x": Command(_cmd_x, "x [arg]", msgs.CMD_X, complete=…, turn_state=…, stands_alone=…)` to that module's `COMMANDS`.
4. For a new module, import it in `repl_commands.py` and add `**module.COMMANDS` to `_ROWS`.
5. To give it a place in /help, add the verb to its group in `repl_commands.HELP_GROUPS`.
6. Completion picks it up on its own: `repl._command_completions` reads the table on every Tab.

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
  2. **Any later token containing `/` or starting with `@`:** filesystem paths. This is checked before the command's own source.
  3. **First word not a command:** the line is prose, so the token is spell-checked with `hunspell -a -d $SPELLCHECK_LANGUAGE`. That gives nothing if hunspell is missing.
  4. **Otherwise, by the command's `complete` source:**
     - `set`: setting keys and `-KEY`. The value after the key completes only for `EFFORT`.
     - `keys`: setting keys.
     - `fset`: entry names.
     - `names`: provider ids and saved logins.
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
| `c-c` | `interrupt` | cancel turn + drop queue; else (idle, or the turn already cancelling) clear line and arm exit; empty line twice within `EXIT_ARM_TIMEOUT` quits; quitting while a cancelled turn still waits on a tool that cannot be interrupted quits without waiting, and the process exit ends the tool |
| `escape` | `cancel_turn` (input) | only while a turn runs, completion menu closed, not searching, not vi insert |
| `c-d` | `eof` | empty line quits; mid-line deletes; at end of non-empty line arms then quits |
| `c-z` | `suspend` | |
| `c-o` | `fold_toggle` | unfold or fold the one marked block (reasoning, a folded tool row or a long result) in the current window |
| `escape up` / `escape down` | `fold_previous` / `fold_next` | move the fold mark to the block above / below it on screen |
| `escape o` | `fold_all` | unfold every block that folds in the current window, or fold them all when none is folded |
| `c-l` | `redraw` | `renderer.clear()` |
| `pageup` / `pagedown` | `scroll_up` / `scroll_down` | the current window, by its height − 2 |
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
bind escape r redraw         # a two-key sequence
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

- **Large pastes** (`js/pastes.py`): the terminal's bracketed paste reaches js as `Keys.BracketedPaste`.
  - In the input buffer, a paste longer than `PASTE_COLLAPSE_LINES` (10) lines or `PASTE_COLLAPSE_CHARS` (1000) characters is stored and shown as `[paste #N +X lines]` or `[paste #N X chars]`. A limit of 0 means no limit.
  - `screen.submit` calls `pastes.expand`, so the model gets the full text.
  - Stored pastes live for the whole process, so a marker recalled from history still expands.
  - The ex line and the search field always get the raw text.
  - A terminal that does not send bracketed paste delivers a paste as keystrokes: every newline in it then acts as Enter.
- **Clipboard image** (`js/clipimage.py`): `PASTE_IMAGE_KEY` (stock `c-v`) reads the clipboard and inserts `[image #N]`.
  - The command is `PASTE_IMAGE_COMMAND` if set; otherwise the first available of `PASTE_IMAGE_BACKENDS` (`wayland` → `wl-paste --type image/png`, `x11` → `xclip …`, `kitty` → `kitten clipboard -g`, which works over ssh).
  - The read times out after `PASTE_IMAGE_TIMEOUT` (5 s).
  - On submit, `attach.split_repl_attachments` turns each kept placeholder into an image attachment. The placeholder stays in the text.
  - Failures print one line (`CLIPBOARD_NONE`, `CLIPBOARD_TOOL_MISSING`, `CLIPBOARD_NO_IMAGE`).
- **`@path` attachments:** `@file` or `@"path with spaces.png"` in a line attaches that file. A bare `@word` that names no file stays in the text.

## History

`prompt_history.PromptHistory` keeps every submitted line in one JSONL file
(`HISTORY_FILE`, unset = `~/.js/var/sessions/history.jsonl`) shared by all js
processes:
- js loads the newest `HISTORY_SIZE` (10000) entries;
- `HISTORY_ORDER cwd` puts this directory's lines first when you browse with Up;
- a collapsed paste is written out whole.
