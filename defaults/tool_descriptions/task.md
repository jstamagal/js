Launch one or more delegated worker agent turns for complex, multi-step work.

Use this when the work benefits from isolated investigation, parallel research,
or a specialized agent persona. Each worker runs autonomously and returns a
single compressed result back to you. The worker's result is not shown
directly to the operator; you must synthesize it in your final response.

When to use:
- Open-ended searches that may require multiple search/read rounds.
- Independent investigations that can happen concurrently.
- Specialized work one of the agents below is described for.
- Verification, research, or codebase exploration that is separable from your
  main editing path.

When not to use:
{{#if read}}
- Reading one known file: use `read`.
- Searching within one known file or two to three known files: use `read`
  directly.
{{/if}}
{{#unless read}}
- Reading one known file is not enough reason to delegate; use the tools on this
  surface directly when possible.
{{/unless}}
{{#if fs_search}}
- Searching exact text, identifiers, or class/function definitions: use
  `fs_search`.
{{/if}}
{{#unless fs_search}}
- Searching exact text, identifiers, or class/function definitions is not enough
  reason to delegate by itself; use a local search path available on this
  surface when possible.
{{/unless}}
- Simple tasks that you can complete with one or two direct tool calls.

Which agent:
- Leave `agent_id` unset for ordinary delegated work: the worker is then the
  agent the SUBAGENT_AGENT setting names, stock `worker`, a lean agent built
  for one delegated job that reports back to you.
- Name another agent only when its description below fits the job better.
  Do not pass your own agent id: an agent written for a chat with the
  operator is the wrong persona for a worker.
- The agents described for delegated work:

{{AGENT_LIST}}

Inputs:
- `tasks` is required to start workers and should contain clear, detailed,
  self-contained prompts.
- Each task is a string prompt.
- `labels` gives each task, in the same order, a few words saying what that
  worker is for (`audit the read tool`). The operator sees them on the lines
  that say a worker started and finished; without one, the line shows the
  task's first line.
- `agent_id` is optional and selects the worker persona and its tools.
- Workers inherit the parent turn's effective configuration and shared instruction
  files; worker persona and model-selection rules still apply.
- `session_id` resumes a worker session. When resumed, the worker keeps previous
  context. When omitted, a fresh worker session is created.
- `tasks` is what the worker reads. The worker's routing — model, reasoning,
  agent_id, session_id — rides the fields, never the prose.

Model and effort:
- A worker runs on its agent.yaml `model:` when it names one, else on the model
  your turn runs on; its effort is its agent.yaml `reasoning:` when it names
  one, else yours. EFFORT the operator set by env, flag or /set beats its
  agent.yaml.
<!--if:model_override-->
- `model` and `reasoning` override both for the workers this call starts and,
  through them, for every subagent they start. Leave them unset by default.
  ONLY set them when the operator explicitly names a model or effort; do not
  pick one on your own.
<!--endif-->

Nesting and budget:
- A worker that has the task tool may start subagents of its own, within
  SUBAGENT_DEPTH_MAX levels. Everything one call of the main agent starts is
  one tree, held to SUBAGENT_TREE_MAX subagents in all; each subagent may
  start at most SUBAGENT_CHILDREN_MAX. A call past either is refused with
  what is left.
- A worker is told at its start where it stands and how many it may start.
  When its workers started subagents, the result says how many.

Parallelism:
- Multiple tasks inside one `task` call run concurrently with a bounded worker
  pool.
- Multiple separate `task` tool calls emitted in one assistant turn also run in
  parallel at the runtime orchestration layer.
- Other tools run in model order: consecutive read-only calls run together,
  and any other call runs alone, after the calls before it.
- Results are restored to the original task/tool-call order before being sent
  back to the model. One task returns the worker's reply verbatim; a fan-out
  returns them numbered under a `TASK_RESULTS` header.

Running, watching, stopping and talking to workers:
- Where the result comes to you on its own, a call starts its workers and
  returns their handles at once; they run while you keep working or answer
  the operator:

      task t1 started: 2 subagents of agent `explore` (t1.1, t1.2), ...
      HANDLE t1 RUNNING

  `t1` is the task, `t1.1` and `t1.2` its workers. Where the result comes
  to you on its own (the start line says so), you never wait on your
  workers: keep working, or end your turn and stay free for the operator.
  Elsewhere (inside a subagent, or a main agent nothing hands results to) a call waits for its workers and
  returns their result unless you pass `background=true`.
- `labels` names each task in a few words ("tests for the parser"); its
  subagent lines, the operator's agents view and your tree show it. Without
  one the label is the prompt's first line, cut short.
- Your workers may start workers of their own, and those theirs. Every one
  of them has a handle `tN.K` you can use: the tree under your tasks is
  yours to watch and steer, at any depth. A worker is named by its handle
  and its run's path (`t3.1 coder-01/explore-01`: explore-01, started by
  coder-01), in the tree and on its subagent lines alike.
- `action="list"`: one line of counts over your whole tree, then each task
  and every worker beneath it, nested under the worker that started it:

      2 tasks, 6 subagents: 3 running (1 model, 1 tool, 1 waiting), 1 queued, 2 done · 182k in 6.1k out
      t1 [running] 2 × coder, background, 1m04s, 1 of 2 done
      ├─ t1.1 coder-01 [waiting] parser tests · gpt-6.2-sol/medium · 1m04s · 20k in 1k out, with 2 below 61k in 2k out · on 2 subagents (t3.1, t3.2)
      │  ├─ t3.1 coder-01/explore-01 [tool] fixture survey · claude-opus-5-5/low · 40s · 41k in 1k out · shell rg -n fixture tests/, 3s
      │  └─ t3.2 coder-01/explore-02 [queued] edge cases · waiting 12s for a slot: SUBAGENT_WORKERS_MAX, 8 running, 1 waiting
      └─ t1.2 coder-02 [done] lexer audit · gpt-6.2-sol/medium · 52s · 61k in 2k out

  The state is live: `model` (a model call: waiting for its first byte or
  writing), `tool` (which tool, its main argument, for how long),
  `waiting` (on its own subagents), `queued` (for a slot under
  SUBAGENT_WORKERS_MAX), `retrying`, `compacting`, `starting`, `pausing`,
  `paused`, then `done`, `error` or `stopped`. Tokens are its own, then with
  everything below it. A finished part of the tree folds to one line with
  its counts; `detail=true` adds each worker's task, tool calls, latest text
  and session.
- `action="poll", handle="t1"`: that task's whole tree unfolded while it
  runs; once it is done, a line saying what its tree did (how many, how
  each ended, tokens) and the result. `handle="t3.1"` shows one worker in
  detail and the tree beneath it.
  A well-formed handle that is unknown or has expired returns an unavailable
  status without using the tool's failure retry budget. Each owner keeps its
  five most recently completed trees by the last job to finish in each tree.
  Trees with running workers or results still due for delivery are kept
  separately. Completed trees with no live owner are reclaimed.
- `action="send", handle="t3.1", message="..."`: talk to a worker. A running
  one reads it at its next tool call, or answers it in a further turn before
  it finishes when it makes none. A finished one answers it in a new turn
  on its own session, with everything it did before, started as a new task
  whose handle the call returns. `handle="t1"` sends it to every running
  worker of that task.
- `action="kill", handle="t1"`: stop the task and everything beneath it,
  background tasks its workers started included. `handle="t1.2"` stops that
  worker and everything beneath it; its siblings carry on. The reply names
  what stopped, what had already finished and anything still ending.
- `action="pause", handle=...`: the worker and everything beneath it hold
  at their next tool call, giving up their slots, until `action="resume"`.
  A message sent meanwhile is read on resume.
- `action="wait", handle="t1", timeout=N` (only where results do not come to
  you on their own): wait up to N seconds for the target, or until it ends
  if you omit `timeout`. Use 0 for an immediate check. After a positive
  wait, a subagent may spend longer waiting to reacquire its worker slot.
- Omit `handle` to use your most recent running task. Blank and malformed
  handles are errors. You reach the tasks
  you started and everything beneath them; `tasks` and `agent_id` are
  needed only to start one.
- When a task you have not polled finishes, its result comes to you in a
  `<js-reminder>` with the line saying what its tree did: at your next tool
  call, with the next user message, or, if you are idle, in a message of its
  own. It is also written to the file the start line names. Do not poll in a
  loop to wait for it: carry on, or end your turn if there is nothing else
  to do; the result starts a new one. To answer "how many are running" or
  "what is it doing", `list` is the answer: never guess from files.
- Subagents and swarm agents retrieve background results with `poll` or
  `wait`. With `SUBAGENT_WAKE` off, a `-p` run can receive an explicit
  background result at a tool boundary during the turn. It can also use
  `poll` or `wait` if it needs the result before the turn ends.

Prompting guidance:
- Include the expected output shape.
- Say whether code changes are allowed or whether the worker should only
  research.
- Include relevant paths, error text, constraints, and success criteria.
- Do not assume a fresh worker can see unspoken context; include what it needs
  unless resuming a session.
- If asking multiple workers to compare areas, make their scopes non-overlapping.

Failure behavior:
- A missing agent returns an error naming it, without starting a worker or
  creating/resuming its session.
- One worker failure returns that worker's error without discarding sibling
  results.
- The depth limit and the tree budget prevent unbounded worker spawning.
- A call that waits for its workers is a task too: it has a handle and shows
  in the tree of whoever is above it, which can poll, pause, message or kill
  its workers while the call waits.

<!--parameters-->

### action

run starts workers; list, poll, kill, pause, resume and send act on your tasks and every worker beneath them by handle; wait too, where results do not come to you on their own.

### agent_id

Worker agent ID; leave unset for the stock worker (SUBAGENT_AGENT). Name one of the agents described above only when it fits the job better. Use the full name for a nested agent, e.g. `meta:workflow-creator`.

### background

Where results come to you on their own (the main agent), ignored: calls always return the handles at once. Elsewhere (inside a subagent, or a main agent nothing hands results to): true returns the handles at once while the workers run; false (the default) waits for their result.

### labels

A few words per task, in task order, naming what each worker is for. Its subagent lines, its window, the task tree and the operator's agents view show it; the worker is not sent it.

### handle

A task (t1) or any worker in your tree (t1.2, t7.3), for poll, wait, kill, pause, resume and send.

### message

What send says to the worker.

### model

Model for the subagent(s) and everything they start, same string as --model. Set it only when the operator names one; omit otherwise.

### reasoning

Reasoning effort for the subagent(s) and everything they start: minimal, low, medium, high, xhigh or max. Set it only when the operator names one; omit otherwise.

### session_id

Optional session id for a worker context.

### tasks

One or more clear, detailed task prompts to run in parallel.

### detail

For list and poll: add each worker's task, tool calls, latest text and session under its line.

### timeout

Seconds to wait for the task or named worker to end. A worker wait returns
that worker's status even while its siblings are running. Omit it to wait until completion, or
use 0 to check immediately. A waiting subagent lends its worker slot and
reacquires a slot before continuing, which can take longer than the timeout.
