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
- `action="list"`: your tasks and each worker's state.
- `action="poll", handle="t1"`: whether it is still running, and for each
  worker its state, the tools it has called, the text it last wrote and its
  session file; the result once it is done. `handle="t1.2"` shows one worker.
- `action="send", handle="t1.2", message="..."`: talk to a worker. A running
  one reads it at its next tool call, or answers it in a further turn before
  it finishes when it makes none. A finished one answers it in a new turn
  on its own session, with everything it did before, started as a new task
  whose handle the call returns.
- `action="wait", handle="t1", timeout=N` (only where results do not come to
  you on their own): block up to N seconds, or until it ends without
  `timeout`.
- `action="kill", handle="t1"`: stop the task. `handle="t1.2"` stops that
  worker alone; the others carry on.
- `handle` defaults to your most recent running task. You see only the tasks
  you started; `tasks` and `agent_id` are needed only to start one.
- When a task you have not polled finishes, its result comes to you in a
  `<js-reminder>`: at your next tool call, with the next user message, or, if
  you are idle, in a message of its own. It is also written to the file the
  start line names. Do not poll in a loop to wait for it: carry on, or end
  your turn if there is nothing else to do; the result starts a new one.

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
- A call that waits for its workers is not a controllable
  task; its progress is visible only through streamed child tool activity and
  the final result.

<!--parameters-->

### action

run starts workers; list, poll, kill and send act on your tasks by handle; wait too, where results do not come to you on their own.

### agent_id

Worker agent ID; leave unset for the stock worker (SUBAGENT_AGENT). Name one of the agents described above only when it fits the job better. Use the full name for a nested agent, e.g. `meta:workflow-creator`.

### background

Where results come to you on their own (the main agent), ignored: calls always return the handles at once. Elsewhere (inside a subagent, or a main agent nothing hands results to): true returns the handles at once while the workers run; false (the default) waits for their result.

### handle

A task (t1) or one of its workers (t1.2), for poll, wait, kill and send.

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

### timeout

Seconds a wait blocks; without it, wait blocks until the task ends.
