# Finding, resuming, continuing and naming sessions

Code: `js/command_line.py` (flags), `js/config.py` (`locate_session_file`),
`js/session_store.py` (names, `find`), `js/session_catalog.py`
(start records, `last_typed`, titles, branches, liveness), `js/session_index.py`
(SQLite index), `rust/sessions/` (the `js-sessions` binary: the picker, its
search grammar and kinds, the lists of `js session`; its README is the contract),
`js/session_cli.py` (`js session`), `js/session_picker.py` (runs the picker), `js/repl_session_commands.py` (slash
commands), `js/run_assembly.py` (what a resume restores; `resume_command`, the
Continue line of `-p` and the REPL's Resume line), `js/prompt_history.py`.

## Flags that do not exist

There is **no** `--continue`/`-c`, `--resume`, `--new` or `--fork`. There is no
lookup by hash or record id. There are no REPL commands `/resume`,
`/title`, `/rename`, `/lastlog`, `/clear`, `/undo` or `/fork`. There are no model-written titles.

## The session flags

```
-s, --session [NAME]   NAME: resume it (this directory's sessions first, then all). Not found: start it.
                       Bare: open the session picker.
--session-key KEY      stable name derived from agent, cwd and KEY (exclusive with --session)
-n, --no-save          skip saving a resumable chat
--last                 resume the chat a person typed in last
-lp [PROMPT]           --last -p PROMPT
--compact SESSION      compact an existing session offline (-p FOCUS, -m MODEL)
-q, --quiet            no Continue line
JS_SESSION=NAME        same as --session NAME
```

### `--session NAME`: lookup order (`config.locate_session_file`)

1. An **absolute path** must name an existing chat directory or its
   `session.jsonl` under `var/sessions`. It is never created.
2. Each `/`-separated part is validated: not empty, not `.`/`..`, no `\`, no
   leading/trailing whitespace, no control characters, UTF-8, ≤ 255 bytes, not
   `session.jsonl`. Refused with `Not a session name: …`.
3. `<this project's directory>/NAME/session.jsonl` (live or rotated).
4. A tail match of a pasted path (`<project>/<chat>`, or a whole
   `…/var/sessions/<project>/<chat>/session.jsonl`), in this project and then
   under the sessions root.
5. `session_store.find`: this project's directory, then the directory named
   after **the start directory itself** (`folder_for(start)`, which differs when
   the run starts below the project root), then every project directory, each also among swarm
   members. More than one hit → `Session X is in more than one directory: …`.
6. Not found:
   - a generated-looking name (`repl-…`, `prompt-…`) is a miss, never created:
     `no session matches NAME`;
   - under `-n`, any miss is that error;
   - a name containing `/` is refused: `A new session's name is one directory name, without /`;
   - otherwise the chat is **created** as `<this project>/NAME/`.

A found chat that was rotated is restored from the archive first.

**Named sessions for scripts work as expected**: `js --session build-42 -p "…"`
creates `var/sessions/<project>/build-42/` on the first run and resumes it on
later runs from any directory (step 5). `/new` from a named chat continues in a
generated `repl-…` chat.

### Bare `--session`: the picker

Needs a terminal on stdin and stdout (else: `The session picker needs a terminal.
Name a session: --session NAME.`, exit 2). On a choice js chdirs to the
session's first start directory, resumes it with **its agent**, and adds `-C
<start dir>` if its first launch used `-C`. Closing with no choice exits 0.

### `--session-key KEY`

Name = `derived-` + sha256 over (agent, resolved cwd, KEY). The key is recorded
as `caller_key` in the start record. Use it when a driver program wants "the same
chat every time for this agent here" without inventing names.

### `--last`, `-lp`

Opens the chat with the newest message a person typed, across every project and
agent (`session_catalog.last_typed`); it goes on with the agent it has. Read from
the chats themselves, newest file first: nothing else records it.

- Typed: a message in the REPL or from an ACP client, and a `-p` or piped run that
  was the foreground command of an interactive shell (`run_from_a_shell`). Its
  start record says `"by_hand": true`.
- Not typed: a `-p` run of a script, a cron job, another program or a js tool, and
  one put in the background with `&`. One that writes to a chat a person typed in
  does not make that chat newer.
- Never looked at: the chats of subagents, swarm agents and benchmark runs. A chat
  without a typed message, an empty one too, is passed over.
- `--agent NAME`: only a chat that is with NAME now.
- None → a line that says so, exit 2. `--last` with `--session` or `--session-key`
  exits 2.

### `-n` with `--session NAME`

Reads the session and writes nothing back. A headless run prints `Session not
saved. Resume unavailable.`

## What a `-p` run prints for resuming

- An unnamed saved `-p` run prints one JSON line on **stderr** at start, unless stderr is a terminal:
  `{"js_session":{"agent":…,"session_id":<display name>,"path":<abs session.jsonl>}}`.
- At every exit (answer, error, ^C), unless `-q` or `-n`, it prints on stderr
  `Continue: <command>`, built from the settled run:
  `js [--agent A] (--model provider/model | --model ROLE | -u …) -r <effort|off> [sampling flags] [--chat --no-tools --no-env --no-agents-md --no-skills --no-mcp --tools … --pi --you-are --system-prompt* --append-system-prompt] [--home DIR] [--isolate|--no-isolate] --session <display name>`.
  `--agent` is left out only when the agent and `DEFAULT_AGENT` are both the stock
  `defaultagent`; without it the chat keeps its agent.
- **Not** carried: `--extra`, `--preset`, `--max-out`, `--template-kwargs`,
  `-f`, `--debug*`, `--json*`. `-C` is, with the jail's root.
- The REPL prints `Resume: js [--agent A] (--model M | -u …) [--home] [--isolate] --session NAME`
  at exit, when the session is saved and has messages.

## What a resume restores

| thing | restored? |
|---|---|
| messages | yes: `memory.load_replay_messages` (marks applied). The REPL prints `Resumed: N prior messages.` and redraws the last `RESUME_EXCHANGES` (3) exchanges |
| **model** | **the last stamp**, not the start model: the newest of an assistant `stamp`, a `/model` switch, or a start record's model. `--model` beats it; naming the stamp's own model keeps the role it ran for, and so its fallbacks. If that provider has no login: `No login for P/M, the model this session last ran on. Continuing on X.` agent.yaml `model:` applies to fresh sessions only, also when another agent takes the chat over (`--agent OTHER`, `/agent OTHER`); one with nothing in it yet counts as fresh |
| reasoning effort | yes, from the stamp, unless `-r` is given |
| system prompt | the recorded `system:` mark, byte for byte (keeps the provider's prompt cache valid). Changed prompt files on disk add one `prompt-changed` reminder and the notice `Agent prompt changed on disk. Session keeps the one it started with.` `--system-prompt*`, `--you-are`, `--append-system-prompt` and `--chat` replace it; an agent that takes the chat over brings its own |
| agent | yes: the last one the file names (a start record or an `agent:` mark), unless `--agent` names another, whose chat it then is for good. One that is gone: the default agent takes the chat, and `No such agent: X, which this session was with. Continuing with Y.` says so |
| `-C` jail root | yes when the first launch used `-C`, however the chat is named; `-C` on the command line beats it |
| `/jail add` binds, `/cd` cwd | from the newest `workspace:` mark; binds only when a jail with the same root is active |
| chat mode (`--chat`) | yes |
| `/set` settings | **no**. Rebuilt from the config files, env and flags each launch; `/save` persists them to settings.json. Exception: `/set MODEL` writes a `model_switch`, which the last stamp follows |
| sampling | no in the REPL; in `-p` only because the Continue line repeats them |
| `$JS_WORK` workspace | yes, from the chat's `workspace` file |
| usage totals | continue from the newest `usage` record |
| cut-off last turn | queues the `turn-cut-off` reminder on the next message |

## `--list-sessions --json`

```bash
js --list-sessions --json | jq -r '.[] | select(.folder=="-home-me-js") | "\(.mtime|strflocaltime("%F %R")) \(.agent) \(.mode) \(.user_turns) \(.name)"' | head
```

- With words (`js session week agent:reviewer --json`) only the chats the
  picker would list for them, in its order.
- Without words, walks every chat file (subagent runs and swarm members included), not the
  index; sorted by mtime, newest first; one JSON array.
- Fields: `agent, name, folder, path, mtime, size, user_turns, in_flight,
  archived, cwd, caller_key, job_id, model, mode, title`.
  - `name`: the display name to pass to `--session`.
  - `agent cwd caller_key job_id model mode`: from the **last** start record.
    `model` is that launch's model, not the resume model.
  - `user_turns`: user messages in the file that opened a turn (not steered, not
    a resume nudge, not js's own reminder), marks not applied.
  - `in_flight`: a process holds the chat now.
  - `title`: newest `/name`, else null.

## The index: `var/cache/sessions.sqlite`

Derived; a missing or damaged one is rebuilt (only `SQLITE_CORRUPT`/`NOTADB`
counts as damage; busy is retried). Deleting it is safe.

- `sessions(id INTEGER PRIMARY KEY, path TEXT UNIQUE, size, mtime_ns, info TEXT, rows TEXT)`:
  `info` is a JSON summary: `agent, cwd, mode, command, title, parent, branch_of,
  branch_point, started, last, turns, messages, tool_calls, replied, final_len,
  models, model_changes, last_stamp, preview, start, user_records`; `rows` is
  `[number, ts, who, heading, id]` per message row.
- `docs` (FTS5, `porter unicode61 remove_diacritics 2`, `prefix='1 2 3'`),
  `rowid = sessions.id`: one row per session; the text is the title plus each
  user/assistant row and each tool row's label and call line. **Tool output is
  not indexed.**
- Updated when a save, `/name` or `/model` leaves the file more than an eighth
  longer than its entry covers, when the REPL ends, and with each listing
  (`js-sessions stale` names files whose size or `mtime_ns` changed);
  rows for gone files are forgotten. The picker opens first and takes in the
  chats that only grew while it is on the screen (fewer than 50 stale files).

Query it read-only:

```bash
DB="${JS_HOME:-$HOME/.js}/var/cache/sessions.sqlite"
# full-text: best matches first (more negative bm25 = better)
sqlite3 -readonly "$DB" "SELECT s.path, round(bm25(docs),2) FROM docs JOIN sessions s ON s.id=docs.rowid
  WHERE docs MATCH '\"compaction model\"' ORDER BY bm25(docs) LIMIT 10;"
# newest sessions with their summary fields
sqlite3 -readonly "$DB" "SELECT json_extract(info,'$.agent'), json_extract(info,'$.turns'),
  datetime(json_extract(info,'$.last'),'unixepoch','localtime'), path FROM sessions
  ORDER BY json_extract(info,'$.last') DESC LIMIT 10;"
```

## Picker search grammar (`/` in the picker, `js session WORD...`)

Terms are ANDed:
- words → FTS5, each word a prefix; `"exact phrase"`;
- `>10`, `<2`, `>=10,<=20`, `=N` → **turn count** (user rows);
- `today`, `yesterday`, `week`, `2026`, `2026-09`, `2026-09-29` → active in that span;
- `agent:GLOB`, `dir:PATH` (exact) / `dir:P/*` (one level) / `dir:P/**` (any depth),
  `mode:-p|repl|quick|subagent|…`, `model:GLOB` (any stamped model).

Hidden by default (`SESSION_HIDDEN_KINDS` = `["empty","quick","subagent","script"]`,
shown with `a` or a matching `mode:`): **subagent** (mode subagent, has a parent,
under `agents/`, or a `task-` chat), **script** (mode in `SESSION_SCRIPT_MODES`,
`["commit"]`), **empty** (no reply), **quick** (≤ `SESSION_QUICK_TURNS_MAX` 1
turn, ≤ `SESSION_QUICK_TOOL_CALLS_MAX` 2 calls, final reply <
`SESSION_QUICK_REPLY_CHARACTERS_MAX` 1000 chars).

`js session WORD...` prints what the picker would list. For the lines themselves use
the SQLite query above or `rg` over `session.txt`.

## The picker

Columns `last mode agent dir turns length name` (`started` under that order);
`•` marks sessions started in the cwd; a branch shows `⎇ #NNNN` in the name
column. The order is `SESSION_SORT` (`last` written to, `started`, `name`,
`turns`); `s` cycles it, and words list best match first until `s`. Under the highlighted
row: `you: <operator's last text>` (harness blocks removed) and `<agent>: <last
line starting with SESSION_STATUS_MARK 📌>`, else its last line.

Keys: `↑/k ↓/j PgUp PgDn Home/g End/G`; **Enter** resume; `s` sort; `v` flat / by dir / by
agent; `/` search; `b` messages; `i` info; `a` hidden kinds; Esc clears the query
or closes; `q` closes, Ctrl-C or Ctrl-D twice too. In the messages screen **Enter branches** at the
highlighted message and `r` resumes at the end. Choosing a session from inside the
REPL re-execs js on it (`Switching to session NAME in DIR`).

## REPL session commands

| command | effect |
|---|---|
| `/session [query]` | the picker (refused while a turn runs) |
| `/name [title]` | append a `title` record; bare prints it |
| `/new` | leave this chat whole, claim a new chat of the same kind, re-exec into it |
| `/rewind [N \| tool]` | move this chat back to before the user's Nth-last message, or before the last step's tool calls; one `rollback_to:` mark |
| `/compact [-m model] [focus]` | compact now (see `compaction-and-context.md`) |
| `/stats` | this run's summary box (also printed when the REPL ends); usage totals by kind and model; message count |
| `/copy [N]` | Nth last answer to the clipboard (`COPY_COMMAND`, `wl-copy`, `xclip`, OSC 52) |
| `/view [N]` | Nth last answer opened in the editor (`EDITOR_PROGRAM`); nothing is sent or saved |
| `/quit [note]` | the note is folded into the last user message as a `<js-reminder>`; `exit`, `quit`, `:q` also quit |
| `/cd`, `/jail add`, `/jail drop` | change cwd / jail binds; each writes a `workspace:` mark that resume restores |

## Prompt history

`HISTORY_FILE` (unset → `var/sessions/history.jsonl`), one line per REPL prompt:
`{"ts","cwd","session","agent","text"}`, pastes expanded. `-p` prompts and
commands with a secret in them are not stored. `HISTORY_SIZE` (10000) entries are loaded; `HISTORY_ORDER` `last` (newest
first) or `cwd` (this directory first). Ctrl-R searches them.

## Branches, and "diverged"

js has **no "diverged session" concept**: no state, flag or message by that name.
What exists:

- **Branch**: a deliberate fork from the picker's message screen (Enter on a
  message). A new chat of the parent's kind, holding the parent's records up to
  that message, with `branched_from` in its start record and `branched-from:
  <parent> #NNNN` in its `session.txt` header. From then on it is an ordinary
  chat.
- **Stale snapshot**: another process changed the history under this one. Saving
  raises `[Errno 116] session changed; reload before saving: '<path>'`; the REPL
  reloads from disk and drops its in-memory turn.
- **Live list ≠ file**: healed silently with `rollback_to:N` + re-append.
- **File gone or cut short while the chat is open**: the next save writes the
  missing messages back and says so.
- **Rotation conflict**: an archive that is not a byte-prefix of the live file;
  `js rotate` leaves both alone.
