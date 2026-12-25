# Subagents: the `task` tool, handles, sessions, swarm

Code: `js/toolkit/subagents.py` (the tool, fan-out, worker runs, model
choice), `js/toolkit/task_jobs.py` (background jobs and handles),
`js/toolkit/subagent_gate.py` (the worker pool), `js/runtime.py` and
`js/turn_dispatch.py` (scheduling tool calls), `js/subagent_windows.py`
(REPL windows), `js/supervisor.py` (REPL job tracking). The model-facing
contract is `defaults/etc/tool_descriptions/task.md`.

## The tool

An agent gets it with `task:eager` (or `task:lazy`) in its `agent.yaml`
`tools:`. Parameters (none required by the schema; `run` needs at least one
non-blank task):

| Parameter | Type | Meaning |
|---|---|---|
| `action` | `run` (default), `list`, `poll`, `wait`, `kill`, `pause`, `resume`, `send` | |
| `agent_id` | string | an agent under `subagents/`, by its name there (`look`, `group/leaf`) or whole (`subagents/look`); any other is refused; required to run tasks: there is no default agent |
| `tasks` | array of strings | one worker per string, run in parallel |
| `labels` | array of strings | what each task is for, shown on its subagent lines, window and tree row; unset is the task's first line cut to 48 columns |
| `detail` | boolean | a poll that shows each worker's tool calls and last text |
| `session_id` | string | resume a worker chat (one task only) |
| `background` | boolean | where results are not delivered automatically: `true` returns handles at once |
| `handle` | string | `tN` or `tN.K` for poll/wait/kill/send |
| `message` | string | what `send` says |
| `timeout` | integer seconds | how long `wait` blocks |
| `model` | string | the worker's model, same string as `--model` |
| `reasoning` | string | the worker's effort (`minimal`, `low`, `medium`, `high`, `xhigh`, `max`; any one word is accepted) |

Only the main agent's `task` tool offers `model` and
`reasoning`, and not while `SUBAGENT_MODEL_LOCK` is on; a call passing one
anywhere else is refused (`ERROR: model and reasoning cannot be set here:
...`). The description tells the model to use what the operator names, and
unasked to set them only for a clear spec (Astra at high) or one effort up after
a try that was too weak.

The tool's description lists every agent under a `subagents/` directory of
the agent roots, by its name there, with its `agent.yaml` `description:`
(`registry.described_agents`, read through `js/agent_catalog.py`). Those are
the only agents a task call runs (`subagents.callable_agent`): an id naming
any other agent, or none, returns
`ERROR: task runs only the agents under subagents/, and 'NAME' is not one of them. ...`
before anything starts. No agent is a tool. The operator's `/agent NAME` and
`/window new agent NAME` run any agent in a window.

## The stock workers

| `agent_id` | takes | changes things |
|---|---|---|
| `look` | finding something out: code, git and chat history, the web, numbers in a file | cannot (`read_only: true`) |
| `do` | code, a machine, a document, a prompt, a benchmark | yes |
| `check` | reviewing a change, trying a program, grading outputs, finding a failure's cause | leaves what it judges as it was |
| `custom` | a role of your own: the brief is its prompt | as the brief says |

`do`, `check` and `custom` may start `look`. The main agent does the planning.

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
  `--no-tools` replaces them), selected from all of js's tools, not the
  parent's surface; a parent's tool ceiling (a swarm's explicit list, for
  example) still bounds it.
- It does not see the parent's conversation. Everything it needs must be in
  the task text (paths, constraints, output shape).
- It inherits the parent turn's effective configuration (route, settings
  marked to reach subagents, cwd, the `-C` jail), its approvals, and refusal
  hooks. It gets its own `JS_WORK`, read ledger and kernel.
- Its result is its last answer (after a `send` that arrived when it had
  already answered, the earlier answer comes first). The parent gets
  nothing else unless the worker writes files.

## Model and effort

Model (`subagents.choose_model`), the first of:

1. the call's `model`, a role's name too (only the main agent's call can name one);
2. the role in `MODEL_ROLES` with the worker's name (`look`, `do`, ..., or
   `NAME` for your own `subagents/NAME`), when something here runs it;
3. the worker's `agent.yaml` `model:` (`inherit` counts as unset);
4. the model the parent's turn runs on.

`SUBAGENT_INHERIT_MODEL` on skips 2 and 3. The stock workers name no model, so
`MODEL_ROLES` (`js auth login`, Roles) is the one place theirs is set; js ships it
empty. A role's fallbacks take over when a request fails for good. A tree under one call runs on the model that call chose
unless a role or an `agent.yaml` names one. Each start records where its model and effort
came from (`model_from`, `effort_from`) on its chat's first record and its
start event.

Then the worker's `models:` profiles are matched against that model (they
can swap its prompt, tools, sampling and effort); they do not pick the model.

Effort, lowest layer first: the worker model's login defaults < the agent
layer (the parent's effort) < env (`JS_EFFORT`) < flags (`-r`) <
`/set EFFORT` < the worker's `agent.yaml` `reasoning:` or profile
`reasoning`, when it names one < the effort of the role that gave it its model;
the call's `reasoning` overrides all of them. So a worker's `reasoning: low` beats an operator's `-r high`, and a
worker with no `reasoning:` runs at the operator's EFFORT if one is set,
else the parent's effort. Seen in a run: a `census` worker
with no `reasoning:` called from a `reasoning: low` parent ran at low.

The start line on stderr names the run by its handle and its path from the
chat, then what it is for and what was chosen; `(i of n)` shows only for a
fan-out, and the window only on the REPL screen:
`*** Subagent t1.1 defaultagent-02/mr-map-01 (1 of 6) started: map the corpus  cpa/gpt-5.6-luna effort low  window 2`.
Its end line: `*** Subagent t1.1 defaultagent-02/mr-map-01 (1 of 6) ok: map the corpus  1m 14s  18,234 tok in  2,210 tok out`.
The REPL's main chat gets it only for one that failed or was cancelled.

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
  TASK_RESULTS agent=subagents/mr/map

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
task t1 started: 3 subagents of agent `subagents/crew/hand` (t1.1, t1.2, t1.3), running while you work.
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
| `send` `tN.K` | to a running worker: `sent to tN.K; it reads it at its next tool call, or as its next turn when it makes none`; it arrives as a board reminder after the worker's next tool result. To a finished one: a new turn in its chat, on the model and effort it ran on; naming another loses the prompt cache of its whole chat, and the reply says so. A bare `tN` works only for a one-worker job. |
| `kill` `tN.K` | `stopping tN.K; the rest of task tN carries on`; the stopped slot reads `STOPPED tN.K was stopped before it finished` |
| `kill` `tN` | cancels the job (waits up to 5 s) |
| `list` | your jobs: `t1 [finished] agent ..., 3 of 3 done, 67s` and one line per worker |

Handles count up per process (`t1`, `t2`, ...) and belong to the agent that
started them. An omitted `handle` means the newest running job, else the
newest finished one.

To continue a worker that has **finished**, `send` to its handle, or use a
`run` with `session_id` set to its chat name (`subagents__census-01`) and one
task; it resumes with its whole history.

## Recursion

`SUBAGENT_DEPTH_MAX` (2): main is depth 0, each worker adds one, and a
worker at the deepest level gets no tool that starts subagents (a call
that reaches past it anyway gets `ERROR: task recursion depth limit
reached (2)`). So main → worker → worker is the deepest chain. A tree, one
main-agent call and everything below it, holds at most
`SUBAGENT_TREE_MAX` (12) subagents, however they share them; the main
agent's own call is never refused, and a subagent's system prompt opens with its place and what it
may still start. Nested `js` processes run
from inline code or a shell tool are new top-level runs and start again at
depth 0.

## Where workers' chats go

A saved parent's workers are chats inside the parent's chat directory:

```text
var/sessions/<project>/<chat>/
  session.jsonl  session.txt  tool-results/ ...
  agents/
    subagents__route__table-01/      session.jsonl  session.txt  reads.json  workspace
    subagents__relay__critic-01/
      agents/subagents__relay__fact-01/
```

The directory is `<agent id with / as __>-NN`, one above the highest number
there, independent of handle numbers. Workers of an unsaved parent are unsaved.
`session_id` accepts that name or an absolute path to a chat inside the
parent's `agents/`; a worker chat that is already running is refused
(`worker session is already running: ...`).

## REPL windows and jobs

In the REPL's screen each worker gets a hidden window when one is free
(`WINDOW_MAX`, 100), streaming its turns; window 1 stays the main chat. Only
the first of a fan-out to find no window free says so. `/window` lists them
as the tree of who started whom, with each one's state, what it is doing and
its task; operations include `show`, `hide`, `goto`, `next`, `previous`,
`up` (the window of the agent that started this one), `kill`,
`kill_finished`, `closed`, `reopen N`, `name`, `new` (a window that
launches the current agent) and `agent ID`; `/window help [OP]` lists them.
Typing in a worker's window steers it while it runs, or runs it again on its
session after it ends: a job of the tree with a handle and a gate slot of its
own, whose result the parent is not told, unless the main agent sends to it
while it runs. Older handles of the chat reach that run too. A session has one
window, whoever continues it. A window closes by itself once its agent has ended, as
`WINDOW_CLOSE` says (`ended`, the default: at once off screen; `seen`: once
its output was on screen; `never`); a named window stays. `/jobs open` (Ctrl-W
a) is the agents pane: every subagent of the main agent's tasks at every
depth, live, with keys to open, message, pause and stop one. `/jobs` lists
the running jobs and prints the tree, and `/jobs stop|pause|resume|restart|send
HANDLE` acts on one; `/cancel ID` cancels by the numeric
job id `/jobs` shows.

## Settings

| Setting | Default | Effect |
|---|---|---|
| `SUBAGENT_DEPTH_MAX` | 2 | deepest worker level |
| `SUBAGENT_TREE_MAX` | 12 | subagents in one tree (one main-agent call and all below it) |
| `SUBAGENT_WORKERS_MAX` | 8 | concurrent workers, process-wide |
| `SUBAGENT_WAKE` | on | deliver results to the top-level agent (and make its calls background) |
| `SUBAGENT_INHERIT_MODEL` | off | workers run on the parent's model, whatever their role or `agent.yaml` says |
| `SUBAGENT_MODEL_LOCK` | off | no call sets `model` or `reasoning` |
| `SUBAGENT_RESULT_SHARE` | on | split the result budget among a call's workers |
| `OBSERVER` | on | audit each finished worker of `OBSERVER_AGENTS` (below) |
| `OBSERVER_MODEL`, `OBSERVER_EFFORT` | unset: the worker's own | the observer's model and effort |
| `OBSERVER_AGENTS` | ["do"] | the agents whose workers are audited |
| `WINDOW_MAX`, `WINDOW_CLOSE` | 100, ended | REPL windows |

Each is also an env var (`JS_SUBAGENT_WAKE=off`), a settings.json
key (`"SUBAGENT_WAKE": false`, in the home's or a project's `.js/settings.json`) and a
`/set` in the REPL.

The observer: when a worker of an agent `OBSERVER_AGENTS` names ends with an
answer, at any depth, js continues its last request once more in the
background, on a copy of its chat, with the snippet `observer` appended
(`etc/snippets/observer.md` in the home replaces it) and only jev allowed to
run; on the worker's own model the chat is a cache read. The report is saved
beside the worker's chat as `observer-<model>.txt`; its `flag:` line goes on
the worker's board to the agent that started it, `flag: none` only on the
board log, anything else delivered, waking it. An agent waits for the observers of
its workers before it ends (`docs/board.md`).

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
under its own chat, with seats on the bus as `<member>.t1.2`. Their questions
and results reach it at a tool boundary or wake it, it does not count as
asleep while one is out, and they are stopped when it ends. Use a swarm when agents must talk
to each other over time; use `task` when a parent needs results.
