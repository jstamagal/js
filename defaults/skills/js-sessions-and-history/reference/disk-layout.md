# Where a chat lives: layout, names, locks, logs, retention

Paths are relative to the js home: `--home DIR`, else `$JS_HOME`, else `~/.js`
(`paths.home()`; the chosen directory is resolved to an absolute path and
exported as `JS_HOME`). Every file name below is a constant in `js/paths.py`.

## The home, the parts that matter for sessions

```
<home>/
  var/sessions/                       sessions_root()
    history.jsonl                     REPL prompt history (HISTORY_FILE unset)
    -<project-slug>/                  one directory per project
      <chat>/                         one directory per chat
      swarm-YYYY-MM-DD-HH-MM[-N]/<member>/   a swarm run, one chat per member
  var/log/                            logs that belong to no chat (unsaved runs, js's own)
    <agent>/<agent>-<pid>.log         request trace of an unsaved run
    <agent>/events.jsonl              DEBUG_LOG events of an unsaved run
    <agent>/compactions/              compaction flights of an unsaved run
    transcript/<agent>/<agent>-<pid>.log   screen log of an unsaved run
    kill.log                          killed command trees (KILL_LOG_FILE unset)
  var/cache/
    images/<sha256>                   one copy of every image any chat sent
    sessions.sqlite                   picker catalog + FTS5 search index (derived, rebuildable)
    agents/<agent>/latest.json        what --last resumes
    agents/<agent>/run.lock           --lock
    jail/<pid>-XXXX/                  a -C jail's private /tmp and ~/.js/tmp
  var/lib/                            state that belongs to no chat (plans, probes, notes)
  var/archive/                        `js rotate` output, mirroring var/ (made on first rotation)
  tmp/                                scratch, swept at start (entries older than TMP_AGE_MAX, 86400 s)
    tool-results/                     spills of a run that saves no chat
  home/<agent>/<chat>/                the chat's workspace, $JS_WORK
```

Only the skeleton (`bin etc etc/agents lib lib/skills var/sessions var/log
var/cache var/lib tmp home` plus the `agents` and `skills` links) is made at
start (`paths.layout_dirs`). Everything else is made by the code that first
writes into it. Code that reads a missing directory treats it as empty.

### Previous-layout homes

A home with top-level `sessions/`, `logs/`, `state/`, `cache/`, `work/`,
`toolbox/` … (`paths.PREVIOUS_LAYOUT_DIRS`) is in the layout before `etc/` and
`var/`. Current js **does not start in it**: it prints `HOME_PREVIOUS_LAYOUT`
("… is in the layout before etc/ and var/, which js no longer reads: …") and
`HOME_PREVIOUS_LAYOUT_STOP`, and exits 2; only `js migrate` (which moves it
into the current layout, with a dry run, a journal and `--revert`) and
`js init -b`/`-a` run there (`js/home.py`, `js/home_migrate.py`). Once a home
has the current layout (`home.current_layout`: its migration is complete, or
`var/` holds records), an old-layout directory that comes back is removed at
start when empty, or named in one warning (`HOME_STRAY_DIRS`) when it holds
files, which `js migrate` files. In a home not yet migrated the old chats are in `<home>/sessions/<slug>/<chat>/`
(the chat directories have the same shape), the old index is
`<home>/cache/sessions.sqlite` and old images are `<home>/cache/images/`. Chats
current js makes go to `var/sessions/` beside them, so **search both roots**
before concluding a session does not exist. `--list-sessions`, the picker and
`--session` see only `var/sessions/`; an old chat's absolute path is refused as
outside it. `js init -b` renames the home to `<home>-YYYY-MM-DD`
and makes a fresh one (`-a` also tars it).

A separate check, `HOME_OLD_LAYOUT`, fires for the older *chat* layout: a
`.jsonl` lying directly in `var/sessions/<project>/` (one file per chat).

## Inside a chat directory

| entry | what it holds | written by |
|---|---|---|
| `session.jsonl` | the record: append-only JSONL, never rewritten. See `record-format.md` | `session_store.append` (exclusive flock + fsync); start records from `session_catalog`, messages and marks from `memory`, usage from `usage.charge` |
| `session.txt` | readable transcript: 4 header lines, a blank, then one `#NNNN HH:MM speaker text` row per message. Derived; never holds tool output | `session_text.refresh` after each write (while `SESSION_TEXT_AUTO_REFRESH` is on), atomic temp + `os.replace` |
| `screen.log` | what the screen showed, ANSI stripped, `[%H:%M] ` timestamps, `<USER> `/`<APE> ` speaker prefixes, every tool call whole | `transcript.TranscriptLogSink` (gate `TRANSCRIPT_LOG`) |
| `debug.log` | request trace: `━━ REQUEST (model_client) ━━` + JSON header, the system prompt and tool schemas once per turn, `── MESSAGES (+n) ──`, compaction `FLIGHT {json}` lines; with `-d`, the concise trace and answer too | `debug_trace.DebugTraceSink` (gate `REQUEST_LOG`) |
| `events.jsonl` | every internal event | only with `DEBUG_LOG on` |
| `undo/` | copies of files before an edit: `undo/<path relative to $HOME, or @/<abs path>>/<HH.MM.SS>[-N]<ext>` | the `undo` tool's `UndoStore` |
| `undo.jsonl` | **beside** `undo/`, not inside it: `{"op":"copy",id,path,ts,kind,copy}` per snapshot, `{"op":"drop",id}` when undone. Nothing is pruned | `UndoStore`, under an exclusive flock of `undo.jsonl` |
| `reads.json` | the read ledger behind read-before-write; also what compaction re-attaches | `toolkit/reads` |
| `images/<sha256>` | hard links of `var/cache/images/<sha256>` (a copy across filesystems). Linked **before** the record naming it is appended | `media.link_into` |
| `tool-results/` | spilled tool results (below) | `toolkit/results`, shell, task jobs |
| `compactions/` | one JSONL flight log per compaction attempt, `YYYY-MM-DD-HH-MM-SS[-N].jsonl` | `compaction_flight.CompactionFlight` |
| `workspace` | one line: the workspace path relative to the home, e.g. `home/defaultagent/repl-…` | `session_store.work_dir` |
| `kernel/`, `plans/`, `probes/` | python kernel output and `kernel.log`; plan tool files; browser/terminal captures | the respective tools |
| `agents/<name>-NN/` | each subagent run, the same shape | `session_store.claim_subagent` |

**`screen.log` and the request trace exist only for the REPL, `-p` and
`--bench` chats.** Subagent runs and swarm members never get them; their
`debug.log`, if one exists, holds only the compaction `FLIGHT {…}` lines. To see
what a subagent did, read its `session.jsonl`/`session.txt`.

`$JS_CHAT`: inside tool messages, an absolute path under the chat directory is
stored as `$JS_CHAT/…` (e.g. `$JS_CHAT/tool-results/result-….txt`) and expanded
back on load. Branches carry those files along.

## The project slug

`paths.project_namespace(cwd)` picks the project directory, `paths.project_slug`
turns it into the directory name.

1. `project_root(cwd)`: the nearest directory at or above `cwd` holding `.git`
   (a dir or file). A submodule's `.git` is skipped and the search climbs to the
   superproject. A linked worktree's `.git` file **is** a root of its own, so a
   worktree files its chats separately from the main checkout. Outside any
   repository, an `.isolate` border is the root.
2. If that root is `$HOME` itself, the namespace is the isolation border, else
   `cwd`.
3. No repository and no border: the start directory itself.

The slug is the resolved absolute path with `/` → `-` and `_` → `-`:
`/home/me/js` → `-home-me-js`, `/home/me/my_proj` → `-home-me-my-proj`. It is
lossy (`/a_b` and `/a-b` collide). Every project directory starts with `-`, which
is how `history.jsonl` is told apart.

Under `-C DIR` the CLI enters the jail and chdirs to DIR before the config is
built, so the project is DIR's. The chat still lives in the home's
`var/sessions/`. With `--home`, the same slug lands under the other home.

## Chat names

- Kinds: `prompt` (`js -p`, also `--commit`), `repl`, `pipe` (piped stdin),
  `task` (a subagent with no parent chat), `swarm`, `bench`
  (`paths.CHAT_KINDS`).
- Generated name: `<kind>-YYYY-MM-DD-HH-MM` in local time, then `-2`, `-3` …
  for more chats of that kind in that minute. Claimed by a plain `mkdir` (first
  to create wins, up to 1000 tries), then an empty `session.jsonl` is created
  exclusively. Regex: `(prompt|repl|pipe|task|swarm|bench)-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}(?:-\d+)?`.
- Caller-given name: `--session NAME`, `JS_SESSION=NAME`, `--session-key KEY`
  (→ `derived-<sha256 of agent, resolved cwd, key>`), a swarm member's
  `session`/name, an ACP session id. Used as given. See
  `finding-and-resuming.md` for validation and lookup.
- Display name (what `--session` takes and what Continue lines print): the
  chat's path under its project directory, e.g. `repl-2026-11-29-11-19` or
  `repl-2026-11-29-11-19/agents/explore-01`.
- `-n`/`--no-save`: the session file is `os.devnull`; nothing is claimed.

## Subagent and swarm directories

- `paths.subagent_dir(parent_chat, agent, n)` = `<parent>/agents/<agent, ':' → '-'>-<NN>`;
  two digits minimum, numbered from 01 per agent name within the parent, keeps
  growing past 99. `meta:creator` run 3 → `agents/meta-creator-03`.
- A subagent's own subagents go into **its** run directory:
  `…/agents/defaultagent-01/agents/coder-02/`. Nesting has no depth limit.
- The child's start record names its parent as `parent_session` (path relative
  to `var/sessions`).
- A parent that saves nothing has children that save nothing. A subagent with no
  parent chat claims a top-level `task-…` chat.
- Resuming a run by `session_id` in the task tool: a run name, or an absolute
  path inside the parent's `agents/`; made when missing.
- Swarm: the bus root's `.swarm-chat` file names the `swarm-…` chat directory
  (claimed under `<ROOT>/.recruit.lock`); each member is a chat
  `<project>/swarm-…/<member>/`.

## Locks

`js/oslock.py`: locks are `flock` on the file or directory they guard; a chat
has no lock files. Holding is per open file description.

| lock | target | mode | when busy |
|---|---|---|---|
| chat hold | the chat **directory** | shared, for the run | first tries non-blocking; if an exclusive holder exists prints `Waiting for {chat}: another process holds it alone.` and blocks |
| worker hold | a subagent run / swarm member directory | exclusive, non-blocking | `ValueError("worker session is already running: …")` |
| journal | `session.jsonl` | exclusive per append (readers shared) | blocks; reopens up to 3× if a rotation swapped the inode |
| home hold | `var/sessions/` directory | shared, whole process | `js init -b/-a` takes it exclusive: "Not moving the home: a js process holds it." |
| undo index | `undo.jsonl` | exclusive | blocks |
| logs | `screen.log`, `debug.log` | shared while open | rotation skips them as "in use" |
| index rebuild | `var/cache/` directory | exclusive | blocks |
| prompt history | `history.jsonl` | exclusive per append | blocks |

Lock *files* js does keep, outside chats: `var/cache/agents/<agent>/run.lock`
(`--lock`; a second `--lock` run of the same agent exits 2), a swarm bus's
`.recruit.lock` and `.lock`, and an ACP chat's `model` file.

**Two js processes on one chat**: both hold it shared, so there is no error, no
warning and no wait. Appends are serialized by the journal lock, so records do
not tear, but the turns interleave. A writer whose snapshot went stale gets
`[Errno 116] session changed; reload before saving` (the REPL then reloads the
history from disk and drops its in-memory turn).

**Liveness**: a chat is live (in flight) while any process holds a lock on its
directory; `oslock.locked()` probes with a non-blocking exclusive lock
(`session_catalog.session_in_flight` → True/False/None; destructive callers
treat None as live). There is no liveness record and no pid file.

## Logs

| log | saved chat | unsaved run | gate (default) | override |
|---|---|---|---|---|
| request trace | `<chat>/debug.log` | `var/log/<agent>/<agent>-<pid>.log` | `REQUEST_LOG` (on) | `REQUEST_LOG_DIR` → `<dir>/<chat name>.log` |
| screen log | `<chat>/screen.log` | `var/log/transcript/<agent>/<agent>-<pid>.log` | `TRANSCRIPT_LOG` (on) | `TRANSCRIPT_LOG_DIR` → `<dir>/<chat name>.log` |
| events | `<chat>/events.jsonl` | `var/log/<agent>/events.jsonl` | `DEBUG_LOG` (off) | — |
| compaction flights | `<chat>/compactions/…jsonl` | `var/log/<agent>/compactions/<agent>-<pid>-<id>.jsonl` | always | `COMPACTION_LOG_DIR` |
| killed processes | — | `var/log/kill.log` | — | `KILL_LOG_FILE` |

- The `*_DIR` overrides name files by the chat directory's bare name, so two
  same-named chats in different projects share one file there.
- `-d`/`--debug` streams the concise per-turn diagnostics and the answer live to
  the terminal as well as the debug sink; the full request trace still goes only
  to the file. `--debug-file PATH` adds a second sink. The two are mutually
  exclusive.
- `/set REQUEST_LOG|TRANSCRIPT_LOG|DEBUG_LOG …` takes effect live in the REPL.
- Screen-log format settings: `TRANSCRIPT_USER_LABEL` (`USER`),
  `TRANSCRIPT_ASSISTANT_LABEL`, `TRANSCRIPT_SPEAKER_FORMAT` (`<{speaker}> `),
  `TRANSCRIPT_TIMESTAMP_FORMAT` (`[%H:%M] `), `TRANSCRIPT_DISABLE_ALL_ON_ERROR`.
- A failing log write never breaks a turn.

## Tool-result spills (`tool-results/`)

- `TOOL_RESULT_INLINE_MAX` (51200 bytes; 0 = never spill): a result over it is
  written whole to the chat's `tool-results/` and the model gets a head of at
  most half the cap plus a notice:
  `[result was N bytes, over TOOL_RESULT_INLINE_MAX (51200); the full text is at <path> — read it on with range {"start_byte": …}, or by line with range {"start_line": …}]`.
- Then `TOOL_RESULT_MAX` (262144) cuts what is left:
  `[truncated: TOOL_RESULT_MAX (N) reached]`. `SHELL_OUTPUT_MAX` (262144) is the
  shell's own head+tail cap.
- Names: `result-<sha256[:16]>.txt` (content-addressed),
  `shell-<job>-<hex8>-stdout.log` / `-stderr.log`, `task-<job>-<hex8>.txt`,
  `pi-bash-…`.
- No chat (`-n`): `<home>/tmp/tool-results/`, or the jail's private
  `~/.js/tmp/tool-results` under `-C`. Under `-C` a chat's `tool-results/` is
  bound read-only into the jail so the agent can read its spills.
- In `session.jsonl` these paths appear as `$JS_CHAT/tool-results/…`.

## Retention

Nothing deletes chats on a timer. Undo copies and spills are never pruned; they
leave with the chat when it is rotated.

### `js rotate [AGE] [--restore [SESSION]] [--dry-run] [--extra KEY=VALUE]`

- Settings: `ROTATE_AGE` (`30d`; `>30d` = untouched ≥ 30 days, `<7d` = touched
  within 7 days; units `h d w`), `ROTATE_AGE_MIN` (`1h` floor, nothing newer is
  ever taken; `0` = no floor), `ROTATE_FORMAT` (`xz` or `gz`).
- Takes every top-level chat and swarm member whose newest `session.jsonl`
  (its runs included) falls in AGE: every file in the chat recursively, except
  `images/`, hidden names, symlinks and already-compressed files. A chat in
  flight or open by another process is skipped as "in use". Also takes files
  under `var/log/` (except `var/log/archive/`) by their own mtime.
- Writes `var/archive/<path under var/>.xz|.gz`, verifies it decompresses to the
  same sha256, and only then unlinks the live file (if size, mtime and inode are
  unchanged and no process has it open).
- Rotated chats still appear in listings and search (`"archived": true` in
  `--list-sessions`). Resuming, appending to or opening one restores every file
  of the chat first ("Restored rotated session … from the archive."). `js rotate
  --restore [SESSION]` restores all, or one chat with its runs.
- `--dry-run` prints each file and `Would rotate N files: … freeing about …`.
- Refuses on a previous-layout home.

### `js cleanup` (workspaces, not chats)

Ages `home/<agent>/…` workspaces (or `CLEANUP_DIRS`) through archived (30 d,
`CLEANUP_ARCHIVE_AGE_MAX`) → gzipped (60 d) → tarred (90 d) under
`var/archive/home/<agent>`, logging every move to `var/archive/cleanup.log`.
