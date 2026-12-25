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
  var/log/                            logs that belong to no chat
    kill.log                          killed command trees (KILL_LOG_FILE unset)
    board.log                         every board message
    schedule/<name>.log               a scheduled job's output
  var/cache/
    images/<sha256>                   one copy of every image any chat sent
    sessions.sqlite                   picker catalog + FTS5 search index (derived, rebuildable)
    agents/<agent>/run.lock           --lock
    jail/<pid>-XXXX/                  a -C jail's private /tmp and ~/.js/tmp, held writes, a chatless run's tool-results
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
("… is in the layout before etc/ and var/, which js does not read: …") and
`HOME_PREVIOUS_LAYOUT_STOP`, and exits 2; only `js init -b`/`-a` run there
(`js/home.py`). Once a home has the current layout (`home.current_layout`:
`var/` holds records), an old-layout directory that comes back is removed at
start when empty, or named in one warning (`HOME_STRAY_DIRS`) when it holds
files. In a home of the layout before the old chats are in `<home>/sessions/<slug>/<chat>/`
(the chat directories have the same shape), the old index is
`<home>/cache/sessions.sqlite` and old images are `<home>/cache/images/`. Chats
current js makes go to `var/sessions/` beside them, so **search both roots**
before concluding a session does not exist. `--list-sessions`, the picker and
`--session` see only `var/sessions/`; an old chat's absolute path is refused as
outside it. `js init -b` renames the home to `<home>-YYYY-MM-DD`
and makes a fresh one (`-a` also tars it).

## Inside a chat directory

| entry | what it holds | written by |
|---|---|---|
| `session.jsonl` | the record: append-only JSONL, never rewritten. See `record-format.md` | `session_store.append` (exclusive flock, fsync on a thread of its own); start records from `session_catalog`, messages and marks from `memory`, usage from `usage.charge` |
| `session.txt` | readable transcript: 4 header lines, a blank, then one `#NNNN HH:MM speaker text` row per message. Derived; never holds tool output | `session_text.refresh` after each write (while `SESSION_TEXT_AUTO_REFRESH` is on): new rows go to its end; whole, by temp + `os.replace`, when an earlier row changed or the file is not as js left it |
| `reads.json` | the read ledger behind read-before-write; also what compaction re-attaches | `toolkit/reads` |
| `images/<sha256>` | hard links of `var/cache/images/<sha256>` (a copy across filesystems). Linked **before** the record naming it is appended | `media.link_into` |
| `tool-results/` | spilled tool results (below) | `toolkit/results`, shell, task jobs |
| `workspace` | one line: the workspace path relative to the home, e.g. `home/defaultagent/repl-…` | `session_store.work_dir` |
| `probes/` | browser/terminal captures | the respective tools |
| `agents/<name>-NN/` | each subagent run, the same shape | `session_store.claim_subagent` |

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

- Kinds: `prompt` (`js -p`, also `js --commit`), `repl`, `pipe` (piped stdin),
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

- `paths.subagent_dir(parent_chat, agent, n)` = `<parent>/agents/<paths.agent_slug(agent)>-<NN>` (`/` → `__`, `:` → `+`);
  two digits minimum, one above the highest number that agent has within the parent
  (from 01), past 99 too. `subagents/do` run 3 → `agents/subagents__do-03`.
- A subagent's own subagents go into **its** run directory:
  `…/agents/subagents__planner-01/agents/subagents__coder-02/`. Nesting has no depth limit.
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
| chat hold | the chat **directory** | shared, for the run | an exclusive holder is waited for: `Waiting for {chat}: another process holds it alone.`; for a chat another js is in, see below |
| worker hold | a subagent run / swarm member directory | exclusive, non-blocking | `ValueError("worker session is already running: …")` |
| journal | `session.jsonl` | exclusive per append (readers shared) | blocks; reopens up to 3× if a rotation swapped the inode |
| index rebuild | `var/cache/` directory | exclusive | blocks |
| prompt history | `history.jsonl` | exclusive per append | blocks |

Lock *files* js does keep, outside chats: `var/cache/agents/<agent>/run.lock`
(`--lock`; a second `--lock` run of the same agent exits 2), a swarm bus's
`.recruit.lock` and `.lock`, and an ACP chat's `model` file.

**Two js processes on one chat**: a REPL, and a `-p` run or an ACP
prompt on a chat a REPL has open, work on a copy under `<home>/tmp/read-only-*/`
(`session_catalog.open_read_only`), say which pid holds the chat, and save
nothing to it. A `-p` run or an ACP prompt on a chat another run holds, and
`--compact`, say which pid holds it and exit 2 before they call a model; of
several that start at once one gets the chat (`oslock.ChatHold.alone`). A writer whose snapshot went stale gets
`[Errno 116] session changed; reload before saving` (the REPL then reloads the
history from disk and drops its in-memory turn).

**Liveness**: a chat is live (in flight) while any process holds a lock on its
directory; `oslock.locked()` probes with a non-blocking exclusive lock
(`session_catalog.session_in_flight` → True/False/None; destructive callers
treat None as live). There is no liveness record and no pid file.

## Logs

A chat has one log, its `session.jsonl`: messages, usage, and `event:` marks for
failures and compaction attempts (`record-format.md`). A run with `-n` keeps
none.

- `var/log/kill.log` (`KILL_LOG_FILE`): every process tree js killed.
- `--debug-file PATH` appends the full request trace to PATH: system prompt, tool
  schemas, each call's messages, and telemetry as `FLIGHT {json}` lines; under
  `-p` also the concise trace and the answer. Nothing writes this trace without
  the flag.
- `--debug` (`-p`) streams the concise trace and the answer live to stdout
  and writes no file. The two flags are mutually exclusive.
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

Nothing deletes chats on a timer. Spills are never pruned; they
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
  `js session --json`). Resuming, appending to or opening one restores every file
  of the chat first ("Restored rotated session … from the archive."). `js rotate
  --restore [SESSION]` restores all, or one chat with its runs.
- `--dry-run` prints each file and `Would rotate N files: … freeing about …`.
- Refuses on a previous-layout home.

### `js cleanup` (workspaces, not chats)

Ages `home/<agent>/…` workspaces (or `CLEANUP_DIRS`) through archived (30 d,
`CLEANUP_ARCHIVE_AGE_MAX`) → gzipped (60 d) → tarred (90 d) under
`var/archive/home/<agent>`, logging every move to `var/archive/cleanup.log`.
