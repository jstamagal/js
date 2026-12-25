# The REPL: commands, input, steering

`js` with a TTY and nothing to run headless opens the REPL
(`js/repl.py` `start_repl`, which sets `JS_MODE=repl`). It always keeps the
input line live: lines typed during a turn are queued or steered, never
blocked.

## How a line is handled

1. Empty → ignored. A subagent window on screen takes non-command lines.
2. A turn-state command (`new session compact cd`, and `jail drop`) during a turn
   → `Turn running. … ^C to cancel, or wait.` `compact auto on|off` goes through.
3. `exit`, `quit`, `:q` (no slash) quit.
4. `/verb …` → the command table: exact verb, case-insensitive, no prefix
   matching (Tab completion does prefixes). Built-in > alias > markdown
   command. An unknown `/word` → `Unknown command`; `/usr/bin/x …`,
   `/README.md`, `//text` go to the model as prose.
5. Prose during a turn with `STEER_MODE now` (stock) → steer inbox: it
   reaches the model at the next tool boundary; a running command or cell
   goes on and does not hold it up. `batch` joins everything
   queued into one message after the turn; `one` runs each line as its own
   turn.
7. Otherwise queued (`Queued. N ahead.`).

## Built-in commands

| Command | Effect |
|---|---|
| `/help [set NAME \| fset NAME \| on]` | Commands, aliases, markdown commands; or one setting's / fset entry's help, or what `/on ^EVENT` keeps back. |
| `/set …` | Settings (settings-and-config.md). |
| `/fset [NAME [VALUE]] \| -NAME \| PAT` | Look entries. |
| `/save [server]` | Write this session's changes to `settings.json` / into the saved login. |
| `/load FILE` | Run a file of commands. |
| `/on [[^]EVENT ["PATTERN"] COMMAND]` | List or add hooks. `^` keeps back what js prints for the event, a pattern picks events by their text, `{ }` holds several commands. |
| `/echo TEXT`, `/xecho [FLAGS] TEXT` | Print a line the model does not see; `/help xecho` has the flags. |
| `/say TEXT` | Send TEXT as the user's message, from an `on` handler or the jsrc too. |
| `/alias [name [body]] \| -name` | Aliases; `$*` takes the arguments. |
| `/exec CMD` | Run a shell command (host, not jail); stdout reaches the model with your next message. There is no `!cmd` escape. |
| `/model [name]` | Switch the focused chat's model; bare opens the picker for it, in any window. `/window N model [name]` selects window N and shows or switches its model. `/set MODEL` remains main/default. |
| `/model list [N]`, `/model refresh` | List the provider's models / refresh models.dev. Logins are `js auth` / `js auth login`'s; `/set PROVIDER`, `BASE_URL` and `API_KEY` change this session's endpoint. |
| `/new` | Keep this chat, start a new one of the same kind, re-exec into it with this run's options (`-m`, `--extra`, `--preset`, ...). |
| `/agent [NAME]`, `/agent prompt` | The agent of the window you are in; with NAME its chat goes on with NAME: prompt, tools, settings, subagents, and its model unless you chose one. `prompt`: that agent's system prompt. |
| `/sessions [WORD...]` | The saved chats, as `js sessions` prints them; `show NAME`, `rename NAME TITLE`; `search [WORD...]` is the picker, and choosing re-execs js there (restoring its `-C`). |
| `/name [title]` | Session title. |
| `/compact [-m model] [focus]` | Compact the focused idle chat (workers need a saved chat); focus `up to here` forces it. |
| `/compact auto on\|off` | `set COMPACTION_AUTO`, in any window and mid-turn. |
| `/stats` | This run's summary box; the calls, tokens and cost by model of the chat in the window you are in; its message count in context. |
| `/copy [N]` | Nth-last answer of the chat in the window you are in, to the clipboard (`COPY_COMMAND`, wl-copy, xclip, OSC 52). A mouse drag copies what it marks. |
| `/view [N]` | That answer opened in the editor; nothing is sent or saved. |
| `/tools [verb [NAME...]]` | Bare: the verbs and the model's tools now (and each MCP server, eager or lazy). `session ENTRY...` changes this chat's tools with agent.yaml's entries, matched as the agent's tool policy matches them (name, aliases, or the name the model sees); `show NAME` prints what the model is sent; `edit NAME` edits a description; `reset` goes back to the agent's own; `rules` prints the policy table. |
| `/skill [name [request]]` | Bare: the skill picker (`SKILLS_DISABLED`); with a name, run it as a turn. |
| `/jobs [op [handle [text]]]` | The running jobs, then the subagent tree; `stop\|pause\|resume\|send\|open HANDLE`, `restart [HANDLE]`, `new AGENT TASK`; bare `open` (or Ctrl-W a) is the agents pane. |
| `/cancel [id \| queued]` | Cancel the turn, a job or a task by its handle; `queued` drops the queued and steering lines and leaves the turn running, also from an alias or an `on` handler. |
| `/window …` | ircII window ops (`list new agent kill kill_finished closed reopen hide show swap goto next previous back up name size keys help …`), each its whole word. |
| `/demo [group]...` | A window drawing one of everything js shows, in the theme in force; `/set` and `/fset` redraw it, `q` closes it. |
| `/cd [dir]`, `/jail add PATH[:rw]`, `/jail drop PATH` | Working dir; jail binds (`-C` only). |
| `/quit [note]` | Quit; the note joins the last user message. |

Commands that run without the REPL (so they work as `on` handlers in `-p`,
pipes and swarm agents): `exec`, `name`, `stats` (the cost alone).

## Markdown commands

`etc/commands/NAME.md` in the home (unless isolated) and in each chain
`.js/etc/commands/` is `/NAME`; nearest wins. Optional frontmatter
`description:`. Placeholders filled once from shell-split arguments: `$1`…,
`$@`/`$ARGUMENTS` (raw text), `${N:-default}`, `${@:N}`, `${@:N:L}`, `$$`.
The expanded body is sent as a normal turn.

## Input

- `@path` / `@"path with spaces"` attaches a file; an image pasted into
  the line (drawn `[image #N]`) attaches too; a missing file becomes a note.
- Ctrl-C: cancel the running turn (partial work kept); queued lines go back
  to the input line;
  idle, or while a cancelled turn still waits on a tool call, two presses
  within `EXIT_ARM_TIMEOUT` (2 s) quit. Esc stops the running tool and the turn goes
  on; again within that time, or with no tool running, it stops the turn.
  Ctrl-D on an empty line quits. A closed terminal (SIGHUP) and SIGTERM end
  the session as Ctrl-D does; js waits 3 s for a tool that does not stop.
- `EDITING_MODE emacs` (stock): Enter sends, one line. `vi`: multi-line,
  Esc then `:` for the ex line — `:x` send, `:w [file]`, `:wq`, `:q [note]`,
  `:e [file]` edit in the editor, `:r file`, `:n text` (note). The editor of
  `:e`, `:n` and `/view` is `EDITOR_PROGRAM`, else `$VISUAL`, else `$EDITOR`,
  else the first of nvim, vim, vi, nano on PATH.
- Pastes over `PASTE_COLLAPSE_LINES`/`PASTE_COLLAPSE_CHARS` show as
  `[paste #N …]`; `PASTE_IMAGE_KEY` (c-v) pastes a clipboard image.
- Keys: `KEYBINDS_FILE`, stock `<home>/etc/keybindings` (`bind KEY… ACTION`,
  `unbind KEY…`). History: `var/sessions/history.jsonl`, Ctrl-R searches.
- `SUBAGENT_WAKE on`: a background task finishing while idle starts a turn
  with its result.

## Startup

Config is built, the session resumed with its stamped model and effort, the
jsrc files replayed through the command table (output swallowed, errors to
the banner), the `/save` baseline snapshotted, then `session_start` fires.
The banner shows MOTD, one line `js · model · agent · /help`,
`Config: isolated at …` when isolated, and startup notices. The prompt mark (`MARK_USER`, `❯`) and the status bar
(clock, windows, provider/model, context tokens, spinner, agent, short
session id, cache %, cost) show no mode; `JS_MODE=repl` does.
