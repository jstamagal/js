# Subagents

Subagents in `js` are implemented by the `task` tool. They are parallel
worker turns. The main agent's call starts them and returns their handles at
once; it lists, polls, kills and sends messages to them through the `task`
tool, and a finished result comes back to it on its own. It does not wait on
them (except in a `-p` run with `SUBAGENT_WAKE` off), so the operator can
talk to it while they run.

Agents are created using prompt directories under `defaults/etc/agents/` (for bundled agents)
or `.js/etc/agents/` (for project/global agents), with an `agent.yaml` manifest
declaring `tools:` (`NAME:modifier` entries, see
[tool-system.md](tool-system.md)) and optional `description:`, `model:`,
`reasoning:`, `max_tokens:`, `snippets:` and `read_only:`.

## The stock four

| agent | for | tools |
|---|---|---|
| `look` | finding something out: code, git and chat history, the web, numbers in a file | only what cannot write |
| `do` | getting something done: code, a machine, a document, a prompt, a benchmark | everything it takes |
| `check` | judging what exists: a change, a program, outputs to grade, a failure without a known cause | what it takes to run it |
| `custom` | a role none of these has: the brief is the prompt | the everyday ones |

`do`, `check` and `custom` may start `look`, and `look` starts none. There is no
planner: the main agent plans.

**Their model** is the role of the same name in `MODEL_ROLES`, so it is set in one
place: `js --login`'s Roles tab, or the settings file. js sets none. For example:

```json
"look": {"model": "gpt-astra >= 6.3", "effort": "low"},
"do": {"model": "claude-opus >= 5.6", "fallback": ["gpt-terra >= 6.1"], "effort": "medium"}
```

`look` only finds, reads or lists; `do` needs judgement; for `check` being wrong
is worse than being slow. A role that is not set, or with nothing here, runs on the
model and effort of the agent that starts it. When a request fails for good the
subagent goes on with its role's next entry, and says so in its window. A subagent of your
own, `subagents/NAME`, takes the role `NAME`. `SUBAGENT_INHERIT_MODEL` on leaves
every role aside.

**Their prompt** is their own `01-prompt.md` and the snippets their `agent.yaml`
lists, in that order:

```yaml
snippets: [subagent-report, subagent-finish, subagent-verified]
```

Each is a file of a line or two, `defaults/etc/snippets/NAME.md`, shared by the
agents it fits. As every stock file, one is replaced for all of them by a file of
the same name in `~/.js/etc/snippets/`. One whose name ends in `-env` is
left out where `*-env.md` files are.

**`look` changes nothing** because of `read_only: true` in its `agent.yaml`, not
because its prompt says so (`ToolRegistry.select`, `Tool.reading`). Such an agent
gets, of the tools on its list, those that write nothing; `fetch` and `browse`
refuse a call that would save, POST or take a screenshot; `kernel`, `edit`, `task` and
the like are left out, and so is every MCP tool. Its `shell` runs under bubblewrap (`jail._read_only`) with every
file read-only but its own `$TMPDIR`, no network, no process it could signal and
no unix socket of a service or terminal. Without `bwrap`, or on a kernel older
than Landlock ABI 9, a command of it is refused. Its web is `fetch`, `browse`
and the search tools; a job on another machine, over ssh, is for `do` or `check`.

## Who may call which agent

An agent's place decides who runs it:

- `subagents/` (stock `defaults/etc/agents/subagents/`, and a `subagents/`
  directory in the home's or a project's agents) holds the only agents
  another agent may start. A `task` call runs one of these and no other
  (`subagents.callable_agent`); naming any other agent is refused with an
  ERROR. The `task` tool's description lists each of them by its name within
  `subagents/` with its `description:` (`registry.described_agents`).
- An agent.yaml `subagents:` list narrows that further for the agent that
  carries it: `subagents: [look]` (names within
  `subagents/`, globs allowed) and its `task` tool lists and starts only
  those; any other name is refused with an ERROR. Without the key, every
  agent under `subagents/` is open; without `task` on its tool list, none is.
- `media/` holds the prompt writers of media generation. Only
  `js generate` and the `generate` tool run them.
- `util/` holds the agents js commands run by name: `util/cleanup` (`js
  cleanup`), `util/commit` (`js --commit`) and `util/swarm-watcher`
  (`jswarm -W MODEL`).
- Every other agent (`defaultagent`, `slim`, the home's personas and
  benchmarks) is for the operator: `js -a`, `/agent`, `js --bench`. No agent
  is a tool.

The operator's own launches are not limited: `/agent NAME` and `/window new
agent NAME` run any agent in a window.

## Generic `task`

Schema:

```json
{
  "tasks": ["inspect the runtime loop", "inspect the registry"],
  "agent_id": "look",
  "session_id": "optional-session"
}
```

Rules:

- `agent_id` is required to run tasks: an agent under `subagents/`, by its
  name there (`look`, `group/leaf`) or whole (`subagents/look`). There is
  no default agent. A call without it, or naming any other agent, is refused
  with an ERROR that lists the agents under `subagents/`. The other actions
  ignore it.
- Each directory name in an agent ID uses letters, digits, underscores and
  hyphens, joined with `/`.
- `tasks` must be a list of strings.
- Empty task strings are ignored; an all-empty list is an error.
- `session_id` is optional, takes a single task, and resumes that worker agent
  session.
- A session with an active worker refuses another concurrent run.
- Depth: the main agent is depth 0 and the workers it starts depth 1. A
  context at depth N may start subagents while N is below
  `SUBAGENT_DEPTH_MAX` (stock 2), so stock lets the main agent's workers start
  subagents once. A subagent at the deepest level gets no `task` tool
  (`subagents._without_fan_out`).

## Parallelism

There are two layers of parallelism:

1. If the assistant emits multiple `task` tool calls in the same turn, the
   runtime dispatches those `task` calls concurrently.
2. Inside one `task` call, each task string runs as a coroutine on the parent's
   event loop.

`SUBAGENT_WORKERS_MAX` caps how many subagents run at once in the whole
process: every depth, every `task` call, foreground and background together.
Past the cap a subagent waits for a slot. A subagent blocked on its own
foreground `task` call (or on `action="wait"`) lends its slot to its children
and takes one back when they are done. It caps how many run at once, not how
many start.

## Fan-out Budget

How many start is held per tree (`js/toolkit/subagent_budget.py`). A tree is
one `task` call of the main agent and everything below it: its workers and
every subagent they start, at any depth.

- `SUBAGENT_TREE_MAX` (stock 12): the most subagents one tree holds, its own
  workers included. The main agent's call is never refused by it; its
  workers count, and what they leave is what all of them may start between
  them.

0 is no cap. A start is reserved in `_prepare_fan_out` before the
subagents run, under the tree's lock; a call that asks for more than is left
is refused with what is left. Each worker is a node of the task tree
(`task_jobs.Worker`); the tree's nodes are what the cap counts.

What a subagent is told: its system prompt opens with the `subagent-place`
snippet (who started it and with how many others, its depth, that its answer
goes back to its parent) and, when it has a tool that starts subagents, the
`subagent-budget` snippet (how many it may start and why). It opens the prompt
so the agent's own prompt stays the last word on its delivery, and siblings
of one call get the same text. A subagent's background start says how many it
may still start.

What the parent hears: a poll lists, per worker, how many subagents it
started of its own; a poll, wait or completion note of a job, and the
`TASK_RESULTS` header of a fan-out that waited, carry one line naming the
workers that started subagents and what the tree holds
(`task_tree.summary_line`).

Result order is stable. Output is returned in the order of the input task list.

If a child fails, the result slot for that child contains `ERROR ...`. Successful
sibling results are kept. A failing child does not sink its siblings.

Foreground child turns share the parent's event loop in both the REPL and
one-shot mode, so cancelling the parent cancels its foreground children.
Synchronous leaf tools run in dispatch threads; read-only groups can run in
parallel.

Each child says when it starts and when it ends, one line each, on stderr in
`-p` and in the REPL's scrollback:

```
*** Subagent t2.1 defaultagent-02/do-01 (1 of 2) started: audit the read tool  claude-opus-5-6 effort medium  window 4
*** Subagent t2.1 defaultagent-02/do-01 (1 of 2) ok: audit the read tool  1m 13s  12,345 tok in  678 tok out
```

After `Subagent` comes its name, the same everywhere a subagent shows (its
lines, its window, the task tree, the agents pane; `task_jobs.agent_name`):
its handle in the task tree, `t2.1`, which the task tool and `/agents` take,
then the run's path from the chat, its `agents/` directories left out:
`subagents__do-02/subagents__look-01` is `subagents__look-01`, started
by `subagents__do-02`, which the main conversation started, and its session
is `<chat>/agents/subagents__do-02/agents/subagents__look-01/`. An unsaved run shows its
agent instead. `(1 of 2)` is its place in a task call of more than one. The
label is what the caller's `labels` gave that task, else the task's first
line, cut to 48 columns. Model and effort are the child's own, after its
`agent.yaml` and the tool call's `model`/`reasoning` are applied; the effort
is what its requests send. The event also carries `depth`, `model_from` and
`effort_from` (below) and the tree's `tree_started` and `tree_max`, counted
on the task tree; the child chat's first record holds the same under
`subagent`, with its provider, effort and the parent's agent. In the async REPL the launch line also names the
subagent's window: each subagent, nested ones included, gets one that shows
everything it streams, takes lines typed in it and closes by itself once the
subagent has ended (user guide, "Windows"); the window overview and the
split-screen window line name it by the same path and label. When every
window holds a running agent, the first of a task call's subagents to find
none free says `no window: WINDOW_MAX (N) windows are open`, the rest say
nothing of a window. The end line says `ok`, `error` or `cancelled`; the
main chat gets it only when it is not `ok`, as the board panel and the agents
pane say who finished. The
lines are the output events `subagent_start` and `subagent_end`
(`js/output.py`), formatted through the `SUBAGENT_STARTED` and
`SUBAGENT_FINISHED` entries. In the REPL window of the agent that started it a
subagent has one dim row, which the end line replaces (red for `error`). A subagent with no window to show it draws
nothing else, kernel cells included. Swarm agents run on
their own path (`js/swarm_run.py`) and report through the swarm's event
stream instead.

## Worker Session State

For each child task:

1. The parent config is copied (`Config.changed`).
2. `agent_id`, `agent_dir`, `sessions_dir`, `session_file`, and `prompts_dir`
   are changed for the child agent.
3. If `session_id` is provided, that child chat is opened or created inside
   the parent chat's `agents/` directory, named as given.
4. Otherwise `<chat>/agents/<agent>-NN/` is claimed, one above the highest
   number that agent has there. A task call with no parent chat to live in claims a chat of
   kind `task`, and its runs go in that chat's `agents/`.
5. The child's new messages are persisted on success, error, or cancellation.
   Its terminal sessions and private Python kernel are closed when it exits.

## Tool Surface Isolation

Child agents do not inherit the parent's selected tool surface.

The child loads `*-prompt.md` and `*-env.md` from its own agent directory
in the nearest project, home or stock layer that defines it. Its `agent.yaml`
`tools:` entries select tools from the full registry. A missing prompt
directory returns an error before creating a worker session.

Child contexts copy:

- cwd
- model
- every `on_context` row of `js/turn_settings.py` (read and file limits,
  tool result and shell output caps, network timeouts, shell, kernel, jail
  and notebook settings)

Child contexts do not inherit:

- selected tool surface
- what the parent's model has read
- search cache

## Predefined Subagent Types

No worker type is built into the runtime: `look`, `do`, `check` and `custom`
are prompt directories like any other.

What exists today:

- `task`: generic subagent runner.
- prompt-directory agents under stock `defaults/etc/agents/`, global
  `~/.js/etc/agents/` and project `.js/etc/agents/`.
- bundled prompt dirs in `defaults/etc/agents/`: `defaultagent` and `slim` at the
  top; `subagents/` (the agents `task` runs); `media/` (the media prompt writers of `js
  generate` and the `generate` tool); `util/` (`util/commit` for `js
  --commit`, `util/cleanup` for `js cleanup`, `util/swarm-watcher` for `jswarm -W`).
- `js cleanup` runs its rules as code, then the `util/cleanup` agent only to
  describe archived work and settle the checkouts the rules left.

## Launch, Watch, Stop, Talk

The shape follows what other harnesses give their main agent. Claude Code's
`Agent` tool runs a subagent in the background (`run_in_background`), the
parent is notified when it completes, `SendMessage` continues an agent by id
(a running one reads it, a finished one resumes with its context) and
`TaskStop` stops one. Codex CLI's multi-agent tools are `spawn_agent`,
`send_input` (steer a running agent), `wait_agent`, `list_agents` and
`close_agent` ([Codex subagents](https://developers.openai.com/codex/subagents.md),
[multi-agent v2 write-up](https://codex.danielvaughan.com/2026/03/30/codex-cli-multi-agent-v2-path-addressing-structured-messaging)).
opencode 2.x replaced the background-agents plugin, whose `delegate`,
`delegation_list` and `delegation_read` returned an id at once and sent a
notification on completion, with native background subagents
([plugin README](https://github.com/kdcokenny/opencode-background-agents)).
js keeps one `task` tool with actions, as its shell and kernel handles do.

**Launch.** The REPL's main agent and `-p` runs with `SUBAGENT_WAKE` on
start every `task` call in the background and get a handle at
once. They receive results automatically and the tool rejects
`action="wait"` so the caller can keep working. Other callers, including
`-p` runs with wake off, wait for the result unless they pass
`background=true`:

```text
task t1 started: 2 subagents of agent `subagents/look` (t1.1, t1.2), running while you work.
...
HANDLE t1 RUNNING
```

`t1` is the job, `t1.K` its K-th worker. When a call waits for its result,
one task returns the worker's text verbatim. A fan-out returns a
`TASK_RESULTS` string numbered in task order.

**The tree.** Every fan-out is a job (`task_jobs.TaskJob`), foreground or
background, at every depth: a call that waits for its workers is a job too.
A job started from inside a subagent's turn hangs under that subagent
(`ToolContext.task_worker` names the worker a context's turns are;
`TaskJob.parent`, `Worker.children`), so from the main agent's jobs the
whole tree beneath them is reachable. Handles are `tN` for a job and
`tN.K` for its K-th worker, unique in the process. A handle reaches a job
when the caller owns it or a job above it (`task_jobs.find`): the
main agent reaches everything beneath its tasks, a subagent what it started
and what that started. The jobs are a list on the context that started them
(`ToolContext.tasks`) and go with it. Its finished trees are kept until there
are more than `KEEP_FINISHED_JOBS` of them (`task_jobs.trim`); a tree with
anything still running, or a result nobody has read, stays.

A node's live state comes from the runtime's own objects
(`task_tree.activity`): `queued` while it waits at the subagent gate,
`paused`/`pausing`, then from its turn's `TurnStatus` `retrying`, `tool`
(name, main argument, seconds), `waiting` (its turn is in a call whose
workers still run), `compacting`, `model` (waiting for the first byte, or
writing), `starting` before its turn has a status; `done`, `error`,
`stopped` once it ended. Tokens come from the session totals (`js.usage`):
a worker's session is charged its calls and those of every worker beneath
it (`usage_chain`), so its own use is that charge less its children's, and
its tree's is its own plus its children's trees, still-running ones included.

**Watch.** `action="list"` returns one counts line over the caller's trees,
then each job's line and its workers' trees (`task_tree.listing`); a
finished job, or a finished worker with nothing running beneath it, folds
to one line. `action="poll", handle="t1"` unfolds that job's tree while it
runs; once it is done, the line saying what its tree did
(`task_tree.summary_line`) and the result. `handle="t1.2"` (any depth)
shows that worker's line, its detail (task, tool calls, latest text,
inbox, session, window) and the tree beneath it. `detail=true` adds the
detail to every line of a list or poll. `action="wait", handle="t1",
timeout=N` blocks up to N seconds, or until it ends; only where results do
not come back on their own. `labels` names each task for its subagent
lines, its window, the tree and the agents pane; without one the label is
the prompt's first line (`task_jobs.task_label`).

**Stop.** `action="kill", handle=...` stops the node and everything beneath
it (`task_jobs.kill_tree`): a job is cancelled (a waited-on one by stopping
each worker, so the waiting call returns their `STOPPED` results), a worker
is stopped alone (`Worker.stop`) and its siblings carry on, and every
background job beneath the node is killed too, which nothing else would
reach. The kill waits up to `KILL_GRACE_S` and reports what was running and
stopped, what had already finished and what was still ending
(`task_tree.kill_text`). ^C on the main turn leaves background jobs
running; `/cancel <id>` stops one supervisor job by id, or a node by
its handle.

**Pause.** `action="pause", handle=...` sets the node and every running
worker beneath it to hold at its next tool boundary and before its next
turn (`Worker.hold`, called from the worker's steer); while held it lends
its gate slot, so a queued subagent can run. `action="resume"` lets them
go on; what was sent meanwhile is read then.

**Talk.** `action="send", handle="t1.2", message="..."`:

- a running worker gets it in its inbox on the board (`Worker.seat`, see
  [The agent board](board.md)), joined with any line typed in its window, as a
  user message at its next tool boundary (the child turn's `steer`), which a
  command, a cell or subagents it waits on do not hold up. What arrives after its last tool call it answers in
  a further turn before the job has its result, and its result is the
  answer it had given followed by that turn's;
- a finished worker answers it in a new turn in its own session, with
  everything it did before, on the model and effort it ran on (its start
  record says `model_from: resumed`), or on the ones `/model` in its window gave its
  chat since. The call starts a new job and returns its handle. An unsaved worker goes on
  with the chat js still holds. A `model` or `reasoning` other than its own makes
  it read its whole chat again without the prompt cache; the reply says so, and a
  new worker with a short brief is the cheaper way to a small follow-up.

A job's handle reaches each of its running workers; a job of one takes `t1`
for its worker, finished or not.

A line the operator types in a finished worker's window goes the same way
(`subagents.start_typed`): a job in the tree with a handle of its own, which
takes a slot at the gate like any other. The agent that started the worker is
not told its result, and a question that run asks is the operator's to answer,
until the main agent sends to it while it runs: from then on both are the main
agent's. A subagent's send to it leaves both with the operator. A run js took with it when it ended is reported at the next resume of
the chat, as an interrupted worker is. Each run that goes on with a chat is linked to the one before it (`Worker.latest`), so `send`, `kill`,
`pause` and `resume` on an older handle reach the run that is going now.

Each job belongs to the context that started it (`ToolContext.task_owner`):
the main agent and each subagent act on their own jobs and the trees beneath
them. `/new` drops the reminder for jobs of the conversation
it ends.

A job runs on the event loop of the turn that started it: the REPL's, or
the one loop of a whole `-p` run (`js/toolkit/task_jobs.py`). The loop
outlives the turn, so a background job does too. Under the REPL a
background job is one `subagent` job of `/jobs`, and each worker of a
waited-on job is one, labelled with its handle.

**The operator's view.** `/agents` and Ctrl-W `a` bring up the agents pane
(`js/agents_view.py`) over the same jobs: one row per worker nested under
the one that started it, grouped by the state of the main agent's own
workers, with keys and `/agents` ops to open a window, message, pause,
resume and stop any of them by handle (user guide, "The agents view").
`/jobs` gives the counts line, under the running jobs and terminal programs.

**Results.** The REPL's main agent and `-p` runs can receive unread job
results in a `<js-reminder>` after the tree summary. Each result is capped
at `TOOL_RESULT_MAX`, and the results in one delivery share the model's
remaining attachment budget. The file holds the full result. Delivery
happens at whichever comes first:

- the main agent's next tool boundary during a turn (the REPL's and
  `-p`'s `steer`), including when a `-p` run explicitly starts work with
  `background=true` and `SUBAGENT_WAKE` is off;
- the next user message (`repl._take_pending_notes`);
- with `SUBAGENT_WAKE` on (default), a turn of its own: in the REPL, when the
  main agent is idle and nothing is queued (`task_jobs.listener`,
  `repl.Turns.advance`); in `-p`, the run waits for every outstanding job after
  the prompt's turn and runs one turn per batch of results
  (`prompt_run`), so the run's answer is the last of them.
  With wake off, a `-p` run ends after its prompt's turn. Poll or wait during
  the turn if you need a result that has yet to arrive.

A swarm agent gets its results at its next tool boundary, or wakes to them when
it sleeps; it has no `wait` either. When its run ends, the subagents it still has
running are stopped.

A subagent has no automatic delivery: it polls or waits for jobs it starts in the
background. One whose wait on its own subagents a question cut short
(`TaskJob.cut_short`) gets that job's result the same way, and waits for it after its turn.

**The board.** Every subagent posts to its board while it works, asks the
agent that started it and waits for the answer, and js posts its model,
commits, pushes, files changed outside its folder and tools it loads: see
[The agent board](board.md). Only its posts, questions, result and an
observer flag reach the agent that started it on their own; with
`SUBAGENT_BOARD_LIVE` on (board-style subagents) its pushes and outside
changes do too.

Not implemented:

- per-task timeout setting
- model-facing per-task endpoint override

## Endpoint And Model Overrides

A subagent's model is the first of (`subagents.choose_model`):

1. the `task` call's `model`, a role's name too (`model_from` "task");
2. the role in `MODEL_ROLES` named as it is within `subagents/`, when something
   here runs it ("role");
3. its `agent.yaml` `model:` ("agent.yaml"); `SUBAGENT_INHERIT_MODEL` on skips
   this and the role;
4. the model the parent's turn runs on ("parent"), also when `model:
   inherit`: the main agent's live model after a `/model` switch, or a
   subagent's own, whatever chose it.

Its effort is the first of: the task call's `reasoning` ("task"); the effort of
the role that gives it its model ("role"), except that an `agent.yaml` naming the
role goes by its own `reasoning:`; its
`agent.yaml` `reasoning:` or its matching model profile's ("agent.yaml");
`EFFORT` from env, a flag or `/set` ("env", "flag", "set"); the effort the
parent's turn runs with ("parent"). The parent's effort is the child's
agent-layer `EFFORT`, which its `agent.yaml` replaces.

Only the main agent's `task` tool offers `model` and `reasoning`,
and only with `SUBAGENT_MODEL_LOCK` off; elsewhere a call that passes one is
refused. So a tree under one call runs on the model and effort that call
chose, or the main agent's own, except where a role or an `agent.yaml` names one.
The model is routed before the child's chat is claimed: a model that does not
route starts nothing.

An agent of your own can carry its defaults in its `agent.yaml`; a role of its
name beats them:

```yaml
# Optional: pin this agent's default model and reasoning effort.
# A provider-prefixed id re-routes the child provider/base/key/headers through
# the model-route resolver; a bare id keeps the parent's provider route.
model: anthropic/claude-sonnet-4
reasoning: high  # off|minimal|low|medium|high|xhigh|max
tools:
  - read:eager
  - fs_search:eager
```

`reasoning:` sets the child default independently of the model. `off`
explicitly disables reasoning; omitting it inherits the parent's effort.
`model: inherit` and `reasoning: inherit` say the inheriting out loud: each
means the same as leaving the key out.
A child's `reasoning:` beats the effort it would inherit (the parent agent's,
or a resumed session's) and any EFFORT the operator gave by env, flag or
`/set`; the role's effort and the task call's `reasoning` beat it.
Invalid values fail agent loading rather than being silently ignored.

Top-level `js --agent <id>` also applies that agent's manifest through the same
route resolver. A one-shot `-p` run applies `model:` and `reasoning:` over the
jsrc files; `-m` / `--model`, `--reasoning`, a `JS_*` env var or `--extra` win
over the manifest, and a resumed session stays on its last stamp. The REPL
and `--bench` apply `model:` and `reasoning:`; `--commit` applies `model:`
only. In those three a configured non-default `MODEL` also leaves the
manifest model unused.

`SUBAGENT_MODEL_LOCK = true` (`Config.lock_subagent_model`) removes the
`model` and `reasoning` parameters of the `task` tool from both the
model-facing description and the JSON schema. The child can still use its role or its own
manifest `model:`; the parent model just cannot override it through a tool
call.

Do not expose raw endpoint URLs as normal model tool arguments unless the goal
is explicitly to let the model route traffic.
