# Subagents: the `task` tool, handles, sessions, swarm

Code: `js/toolkit/subagents.py` (the tool, fan-out, worker runs, model
choice), `js/toolkit/task_jobs.py` (background jobs and handles),
`js/toolkit/subagent_gate.py` (the worker pool), `js/runtime.py` and
`js/turn_dispatch.py` (scheduling tool calls), `js/subagent_windows.py`
(REPL windows), `js/supervisor.py` (REPL job tracking). The model-facing
contract is `defaults/tool_descriptions/task.md`.

## The tool

An agent gets it with `task:eager` (or `task:lazy`) in its `agent.yaml`
`tools:`. Parameters (none required by the schema; `run` needs `agent_id`
and at least one non-blank task):

| Parameter | Type | Meaning |
|---|---|---|
| `action` | `run` (default), `list`, `poll`, `wait`, `kill`, `send` | |
| `agent_id` | string | the worker agent, full id for nested ones (`meta:workflow-creator`) |
| `tasks` | array of strings | one worker per string, run in parallel |
| `session_id` | string | resume a worker chat (one task only) |
| `background` | boolean | where results are not delivered automatically: `true` returns handles at once |
| `handle` | string | `tN` or `tN.K` for poll/wait/kill/send |
| `message` | string | what `send` says |
| `timeout` | integer seconds | how long `wait` blocks |
| `model` | string | the worker's model, same string as `--model` |
| `reasoning` | string | the worker's effort (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`; any one word is accepted) |

`model` and `reasoning` are hidden from the schema when
`SUBAGENT_MODEL_LOCK` is on. The description tells the model to set them
only when the operator names a model or effort, and to put routing in the
fields, never in the prose of a task.

There is no catalog of agents in the tool: `agent_id` is a plain string.
An unknown id returns
`ERROR could not load agent 'NAME': unknown agent 'NAME'; searched <paths>`
before anything starts. Separately, every agent in the roots is also a
direct tool named after it (`:` becomes `__`, so `relay:critic` is
`relay__critic`), selectable in `tools:` like any tool, taking `tasks`,
`model`, `reasoning` and `background`. A top-level agent whose name equals a
built-in tool is not exposed that way (a notice says to rename it), nor is a
nested one whose generated name collides or is over 64 characters (use
`task` with its full id).

## What a worker is

A worker is a fresh conversation of agent `agent_id`:

- Its system prompt is its own agent's prompt files, preceded by the same
  instruction files as the parent (`JS.md`/`AGENTS.md` of the home and the
  project chain), expanded with the worker's own session variables
  (`%%CURRENT_SESSION%%` is `<parent chat>/agents/<name>-NN`).
- Its `N-user.md`/`N-agent.md` exchanges run first (an unpaired user file is
  a live turn, with `%%PROMPT%%` empty), then the task text is sent
  **verbatim** (trimmed, not expanded, no wrapper) as a user message. A
  control word in its exchanges ends the exchanges only; the task still runs.
- Its tools are its own `agent.yaml` `tools:` (a run-wide `--tools` or
  `--no-tools` replaces them), selected from a fresh registry, not the
  parent's surface; a parent's tool ceiling (a swarm's explicit list, for
  example) still bounds it.
- It does not see the parent's conversation. Everything it needs must be in
  the task text (paths, constraints, output shape).
- It inherits the parent turn's effective configuration (route, settings
  marked to reach subagents, cwd, the `-C` jail), its approvals, and refusal
  hooks. It gets its own `JS_WORK`, read ledger, undo history and kernel.
- Its result is its last answer (after a `send` that arrived when it had
  already answered, the earlier answer comes first). The parent gets
  nothing else unless the worker writes files.

## Model and effort

Model (`subagents.py`, the precedence comment above `chosen`):

1. the call's `model`, unless `SUBAGENT_MODEL_LOCK` is on;
2. the parent's model, if `SUBAGENT_INHERIT_MODEL` is on;
3. the worker's `agent.yaml` `model:` (`inherit` counts as unset);
4. the parent's model.

Then the worker's `models:` profiles are matched against that model (they
can swap its prompt, tools, sampling and effort); they do not pick the model.

Effort, lowest layer first: the worker model's login defaults < the agent
layer (the parent's effort, replaced by the worker's `agent.yaml`
`reasoning:` or profile `reasoning` when set) < env (`JS_EFFORT`) < flags
(`-r`) < `/set EFFORT`; the call's `reasoning` overrides all of them. So an
operator's `-r high` beats a worker's `reasoning: low`, and a worker with no
`reasoning:` runs at the parent's effort. Seen in a run: a `census` worker
with no `reasoning:` called from a `reasoning: low` parent ran at low.

The start line on stderr shows what was chosen:
`*** Subagent 1 of 6 started: mr:map (task)  cpa/gpt-5.6-luna  effort low  2 tools  session mr-map-01`.

## Parallelism and results

- Tasks in one call run concurrently; separate `task` calls in one model
  message also run concurrently (unless the same message also calls other
  async tools, which keeps model order). `SUBAGENT_WORKERS_MAX` (8) bounds
  running workers across the whole process, at every depth; extra workers
  queue. A worker blocked on its own foreground fan-out, or on an untimed
  `wait`, lends its slot to its children; a timed `wait` keeps it, so deep
  background trees can fill the pool.
- One task returns the worker's answer as is (`(no final response)` if
  empty). Several return:

  ```text
  TASK_RESULTS agent=mr:map

  1. <answer of task 1>

  2. <answer of task 2>
  ```

  in task order. A failed worker's slot holds its error; siblings are kept.
- With `SUBAGENT_RESULT_SHARE` on (default), each of N workers gets
  `TOOL_RESULT_MAX / N` bytes; larger results are cut with a marker. The
  combined result is then subject to the normal tool-result caps
  (`TOOL_RESULT_MAX`, spill above `TOOL_RESULT_INLINE_MAX`). Big outputs
  belong in files the worker writes.

## Foreground, background, delivery

| Caller | A `task` run call |
|---|---|
| REPL main agent | always background: handles at once, result delivered |
| `-p` main agent, `SUBAGENT_WAKE` on (default) | always background, result delivered; outstanding results are drained into follow-up turns before js exits |
| `-p` main agent, `SUBAGENT_WAKE` off | foreground (waits) unless `background=true` |
| a worker (any depth) | foreground unless `background=true` |

"Delivered" means: when an unpolled job finishes, its result comes in a
`<js-reminder>` at the agent's next tool call, with the next user message,
or (REPL, wake on) as a turn of its own. Delivered-to agents may not `wait`
(`ERROR: wait is for subagents. Your tasks' results come to you on their
own: ...`). A foreground call is not a job: it has no handle and cannot be
polled.

Background start reply (seen in a run):

```text
task t1 started: 3 subagents of agent `crew:hand` (t1.1, t1.2, t1.3), running while you work.
With the task tool: action="poll", handle="t1" shows how each is doing; action="send", handle="t1.1", message="..." talks to one; action="kill" stops the task, or one subagent by its handle; action="wait", handle="t1" blocks for it.
When it finishes its result is written to <chat>/tool-results/task-t1-978a3536.txt; poll or wait on it to read it.
HANDLE t1 RUNNING
```

## Handles

| Action | Semantics |
|---|---|
| `poll` `tN` | running: each worker's state (`waiting`, `running`, `done`, `error`, `stopped`), elapsed time, its task's start, tool-call count and the latest tool names, its last text, its session file; finished: the whole result, which also stops its reminder |
| `poll` `tN.K` | that worker's report only |
| `wait` | the whole job, even when given `tN.K`; with `timeout` it returns the current report when time is up (the job keeps running) |
| `send` `tN.K` | to a running worker: `sent to tN.K; it reads it at its next tool call, or as its next turn when it makes none`; it arrives as a user message after the worker's next tool result. A bare `tN` works only for a one-worker job. |
| `kill` `tN.K` | `stopping tN.K; the rest of task tN carries on`; the stopped slot reads `STOPPED tN.K was stopped before it finished` |
| `kill` `tN` | cancels the job (waits up to 5 s) |
| `list` | your jobs: `t1 [finished] agent ..., 3 of 3 done, 67s` and one line per worker |

Handles count up per process (`t1`, `t2`, ...) and belong to the agent that
started them. An omitted `handle` means the newest running job, else the
newest finished one.

To continue a worker that has **finished**, use a `run` with `session_id`
set to its chat name (shown in the start line, e.g. `census-01`) and one
task; it resumes with its whole history. A `send` to a finished worker is
meant to do the same, but in the current code it fails: the new job's
result is `ERROR ValueError: Not a session name: 'session.jsonl':
session.jsonl is a chat's record, not a chat` (it passes the session file
where a chat directory is expected).

## Recursion

`SUBAGENT_DEPTH_MAX` (2): main is depth 0, each worker adds one, and a
worker at the limit gets `ERROR: task recursion depth limit reached (2)`.
So main → worker → worker is the deepest chain. Nested `js` processes run
from inline code or a shell tool are new top-level runs and start again at
depth 0.

## Where workers' chats go

A saved parent's workers are chats inside the parent's chat directory:

```text
var/sessions/<project>/<chat>/
  session.jsonl  session.txt  screen.log  debug.log  tool-results/ ...
  agents/
    route-table-01/      session.jsonl  session.txt  reads.json  undo.jsonl  workspace
    relay-critic-01/
      agents/relay-fact-01/
```

The directory is `<agent id with : as ->-NN`, the first free number,
independent of handle numbers. Workers of an unsaved parent are unsaved.
`session_id` accepts that name or an absolute path to a chat inside the
parent's `agents/`; a worker chat that is already running is refused
(`worker session is already running: ...`).

## REPL windows and jobs

In the REPL's screen each worker gets a hidden window when one is free
(`WINDOW_MAX`, 9), streaming its turns; window 1 is the main chat. `/window` lists them;
operations include `show`, `hide`, `goto`, `next`, `previous`, `kill`,
`name`, `new` (a window that launches the current agent) and `agent ID`.
Typing in a worker's window steers it while it runs, or starts another turn
on its session after it ends (that turn does not change the parent's
result). Unseen windows close when the worker ends unless
`WINDOW_KEEP_UNSEEN` is on. `/jobs` lists running jobs and main-agent
handles; `/cancel ID` cancels by the numeric job id `/jobs` shows.

## Settings

| Setting | Default | Effect |
|---|---|---|
| `SUBAGENT_DEPTH_MAX` | 2 | deepest worker level |
| `SUBAGENT_WORKERS_MAX` | 8 | concurrent workers, process-wide |
| `SUBAGENT_WAKE` | on | deliver results to the top-level agent (and make its calls background) |
| `SUBAGENT_INHERIT_MODEL` | off | workers run on the parent's model, ignoring their `model:` |
| `SUBAGENT_MODEL_LOCK` | off | ignore the call's `model`; hide `model`/`reasoning` from `task` |
| `SUBAGENT_RESULT_SHARE` | on | split the result budget among a call's workers |
| `WINDOW_MAX`, `WINDOW_KEEP_UNSEEN` | 9, off | REPL windows |

Each is also an env var (`JS_SUBAGENT_WAKE=off`), a jsrc line
(`set SUBAGENT_WAKE off`, in the home's or a project's `.js/jsrc`) and a
`/set` in the REPL.

## Swarm, briefly

A swarm is a set of long-lived peer agents on a file-backed bus, not a
parent waiting on children (`js/swarm.py`, `js/swarm_run.py`,
`js/toolkit/bus_tools.py`). Launch: `python -m js.swarm run SPEC.json`
(there is no `js --swarm` flag). The spec needs `root` (the bus directory:
`log.jsonl`, inboxes, claims, a work board) and `agents`, each with a unique
`name` and optional `agent`, `model`, `effort`, `opener`, `session`, `cwd`,
`seat_file`, `opts` and `tools` (`tools: []` gives only the bus tools; a list
caps the tools of the member and its workers and turns MCP off).
`slots`/`SWARM_ACTIVE_MAX` caps concurrently active turns. Members talk with
the bus tools `send`, `who`, `claim`, `release`, `subscribe`, `wake_me`,
`retire`, `recruit` and the board tools `post_task`, `take_task`,
`finish_task`, `tasks`; idle members wait without calling a model and wake
on inbox messages. Operators use `python -m js.swarm send|members|quiet|cells|post ROOT ...`.
Transcripts go to `<home>/var/sessions/<project>/swarm-.../<member>/` (the
member's `session` renames or relocates it).
A member can still use `task`; its workers are ordinary subagents filed
under its own chat and are not on the bus. Use a swarm when agents must talk
to each other over time; use `task` when a parent needs results.
