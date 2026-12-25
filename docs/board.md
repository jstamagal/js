# The agent board

Every agent js runs has a seat on one bus, and every subagent's board is what
it and js post there while it works (`js/board.py`). The spec is
`docs/specs/agent-board.md`.

## Seats

The bus is the swarm's (`js/swarm.py`): a room is a directory, each seat in it
has an inbox, every message is a line of the room's `log.jsonl`.

- The main agent of a REPL or `js -p` run has the seat `main` in a room of its
  own, `var/boards/<chat>-<pid>/` (`board.open_main`). The room goes when the
  run ends.
- Each subagent, at any depth, sits in the room of the agent that started it,
  under its task handle (`t1.2`), and reports to that agent's seat
  (`Agent.up`). Its seat is given when its job opens (`task_jobs.open_job`),
  so a message reaches it while it is still queued, and given up when its run
  ends.
- A swarm agent's seat is its name on the swarm's bus; the subagents it starts
  sit there as `<name>.t1.2`.
- What the operator launches himself (a window's agent) reports to `owner`:
  its posts are on the board and in nobody's inbox.

`ToolContext.seat` holds an agent's seat. `task action="send"`, `/agents send`
and the agents pane's `m` put a message in a worker's inbox; the worker reads
its inbox at its next tool boundary (`Worker.steer`), or as a turn of its own
when it makes no more tool calls.

## What a board holds

A worker's board opens with the exact brief it was given (`brief`), then the
model and effort it runs on (`start`). Then:

- `post`: what the worker posts with its `post` tool: milestones, findings.
- `ask`: a question from its `ask` tool. The worker waits, with no model call,
  for a message from the seat it reports to or from the owner
  (`board.ask`), lending its subagent slot meanwhile; the agents pane lists it
  under "needs you". A question from below cuts short a parent's wait on its
  subagents (a foreground `task` call, `action="wait"`): the job goes on in
  the background (`TaskJob.cut_short`), its result comes back as a background
  task's does, and the parent waits for it after its turn.
- `git`: the commits, branch moves and pushes it makes, from any git it runs
  however it runs it (`board.git_env`, `js/board_hook.py`): three hooks from
  git config (`reference-transaction`, `pre-push`, and `post-checkout`, which
  names a worktree or clone it adds) in the environment of every program its
  tools start, run beside the repository's own hooks.
- `changed`: files it changed, outside its own places or in them
  (`js/board_watch.py`).
- `tool`: each tool it loaded through tool discovery, which it did not start
  with (`board.Pickups`).
- `result`: when its run ends, how it ended (finished, failed, stopped),
  after how long, and the first line of its result.
- `observer`, `observer-clean`: once it has ended, what the observer found
  reading its chat (below).

A line is either delivered or telemetry, by the bus's own `deliver`.
Delivered: its `post`s and `ask`s and an `observer` flag; for a board-style
worker (`SUBAGENT_BOARD_LIVE` on) a push and a `changed` outside its own
places too. A normal worker (the default) keeps those two on its board, and
its result's digest names them. These go to the inbox of the agent it
reports to and wake it when it is idle. The main agent gets them as
background task results come (`<js-reminder>` at its next tool call, or a
turn of its own with `SUBAGENT_WAKE` on; `repl._finished_task_notes`,
`prompt_run`); a subagent gets them at its next tool
boundary. Telemetry: `brief`, `start`, `tool`, `result`, every other `git` line
(commits, branches, resets, rebases), a `changed` in its own places, and
`observer-clean`. These are logged for the board log, `js board` and the
agents pane, and never reach the parent's context.

The worker's result ends with a digest of its board (`board.digest`): the
model and effort it ran on, its git lines, the files it changed outside its
own places, and the tools it picked up.

    t1.1's board: ran on cpa/claude-opus-5-6, effort high.
    git:
      committed 1a2b3c4d "Fix the parser" on fix in ~/.js/home/fix-wt
      pushed 1a2b3c4d to origin/main in ~/js
    changed outside its folder:
      wrote ~/.bashrc
    picked up: native:browser_probe

## The observer

When a worker of an agent `OBSERVER_AGENTS` names (default `["do"]`) ends
with an answer, at any depth, js audits its chat in the background
(`js/observer.py`): one more turn that continues the worker's own last
request, with the same system prompt, the same tool list and its whole chat,
and the snippet `observer` appended as one user message
(`defaults/etc/snippets/observer.md`; `etc/snippets/observer.md` in the home
replaces it). On the worker's own model and effort, the default, the request
is the worker's last one plus that message, so its chat is read from the
prompt cache; `OBSERVER_MODEL` and `OBSERVER_EFFORT` run it on another.

The turn runs on a read-only copy of the chat in the scratch directory
(`session_catalog.open_read_only`), so every file of the worker's chat stays
as it was. Every tool call but jev is refused with an error, as the prompt
tells the model. Its answer is saved beside the chat as
`observer-<model>.txt` (`observer-claude-opus-5-6.txt`), the report of the
latest audit, with a last line saying how many of the first call's prompt
tokens were read from the cache.

Its `flag:` line goes on the worker's board to the agent that started it,
with the report's path: `flag: none` as `observer-clean`, telemetry that
never reaches that agent's context; any other flag, and a turn that fails,
as `observer`, delivered, which wakes it. An agent does not end while an
observer still reads one of its workers: a `-p` run waits for them as for
its background tasks (with `SUBAGENT_WAKE` off it only waits, so the reports
are saved), a subagent before its last look at its inbox. An observer still
running when a REPL exits ends with it, and saves no report. `OBSERVER off`
runs none.

A worker that fails, is stopped, or has no saved chat (under `-n`) is not
audited. Swarm agents are not: their seat reports to no one, so a flag would
wake nobody. The subagents a swarm agent starts are task workers, and are.

## Files changed outside a worker's folder

Every program a worker's tools start (shell, terminal sessions, kernel, and
whatever those run) is started with `js/board_shim.c` preloaded (`LD_PRELOAD`,
built with the system's C compiler the first time it is needed and kept in
`var/lib/board/`). The shim adds a line to the worker's log,
`<room>/<seat>/writes`, for each file a program opens for writing, creates,
renames onto or removes and each directory it makes; the worker's file tools
add theirs from `ToolContext.snapshot`. A thread of js reads the logs while
workers run and posts each burst as at most two lines: its changes outside the
worker's own places, delivered only for a board-style worker
(`SUBAGENT_BOARD_LIVE`), and its changes in them, as telemetry.

The log is written by the worker's own processes, so a line is that worker's
whatever else runs on the machine (the owner's editor, other agents, builds),
and nothing is watched or walked. Watching the filesystem (inotify, fanotify)
says what changed but not who changed it; tracing system calls (ptrace,
seccomp) would stop `sudo` and setuid programs and slow every open. Not seen:
statically linked programs, programs that drop the environment they were given
(`env -i`, `sudo`), and anything in a `-C` jail, which cannot write outside its
directory anyway. Without a C compiler the board says so, and only the file
tools' changes are posted.

A worker's own places are its working directory (unless that is the home
directory or /) with the git repository or worktree that holds it; every js
workspace (`~/.js/home/`); the trash and uv's tools and Pythons
(`~/.local/share/Trash`, `~/.local/share/uv`); every directory it made; and
every git worktree or clone it added. What it made or added is kept in its
chat (`own-folders`), so a resumed worker has it in every later run. A
directory it makes in js's own configuration (`~/.js` outside `home/`: its
agents, `jsrc`, `settings.json`) stays the owner's, and changes there count
as outside. Caches, build output, `.git`, `/tmp` and js's var files are not
posted at all.

## Following it

Every room echoes its messages, as text, to `var/log/board.log` (`Room.set_echo`):

    06:29:41 repl-2026-12-18-06-29-573611 t1.1 -> main changed: outside its folder: wrote ~/.config/app/settings.txt

The REPL pins the newest note of each of the main agent's subagents at the
top of its screen, in the board panel (`js/board_panel.py`): one row a
subagent, its handle, the note's kind and first line, for the
`BOARD_LINES_MAX` heard from last (default 4; 0 hides it). The row goes once
the subagent has ended and the main agent has its result
(`task_jobs.result_due`). A message counts when it was delivered to `main` (the log line
of one logged for the board alone carries `"delivered": false`), and so
does a worker's `result` line: when a worker's run ends js posts how it
ended, after how long, and its result's first line (`finished after 4m12s:
…`, `failed`, `stopped`), as telemetry, since the result itself reaches its
parent with its task's (`board.ended`). A post or a question of a subagent the
owner's own line started (`board.OwnerSeat`) counts too: the panel is where he
sees it. The panel reads the room's log
(`board.Received`), never the inbox, so the agent gets every message as
before. Its colours are the /fset entries `COLOR_BOARD_TEXT` and
`COLOR_BOARD_BACKGROUND`, its row the format `BOARD_PANEL_LINE`.

`js board` prints the latest entries and follows the log; `js board WHICH`
follows one room (the start of its name) or one seat. A `--debug` run prints the
command for its room when its first subagent starts. The agents pane shows a
worker's latest board lines when its row is open.

`js say TEXT` sends TEXT to the main agent of the newest running js (`--room`
picks another); `js say t1.2 TEXT` to one of its subagents. It reads it at its
next tool call, or wakes to it when idle; a `-p` run that waits on its
subagents wakes to it too. Typed in the REPL, `/say TEXT` is your own message to
the chat of that window.
