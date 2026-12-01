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
- Reading one known file, or searching two or three known files: use `read`.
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
  reason to delegate by itself; use a local search path on this surface.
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
- `tasks` holds the prompts, one worker each; the worker reads only that, so
  make each clear, detailed and self-contained. Routing (model, reasoning,
  agent_id, session_id) goes in the fields, never the prose.
- `session_id` resumes a worker session with its previous context; omitted, a
  fresh session starts.
- Workers inherit your turn's configuration and shared instruction files.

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

Running workers:
- Tasks in one call, and `task` calls in one turn, run in parallel. Results
  come back in task order.
- Where results come to you on their own, a call returns the workers' handles
  at once and they run while you work; the result arrives later in a
  `<js-reminder>`. Elsewhere a call waits for its workers unless
  `background=true`. The start line says which, and how to watch, talk to and
  stop them.
- Workers may start workers of their own, within SUBAGENT_DEPTH_MAX levels and
  SUBAGENT_TREE_MAX subagents per tree. Every one has a handle you can act on.
- To answer what your workers are doing, use `action="list"`; never guess from
  files.

Prompting guidance:
- Include the expected output shape.
- Say whether code changes are allowed or whether the worker should only
  research.
- Include relevant paths, error text, constraints, and success criteria.
- Do not assume a fresh worker can see unspoken context; include what it needs
  unless resuming a session.
- If asking multiple workers to compare areas, make their scopes non-overlapping.

<!--parameters-->

### action

`run` (the default) starts workers from `tasks`. `list` shows all your tasks and every worker beneath them, with what each is doing. `poll` shows one task or worker by `handle`, and the result once it is done. `send` passes `message` to a worker, or to every running worker of a task; a finished worker answers it in a new turn. `kill` stops a task or worker and everything beneath it. `pause` holds a worker and everything beneath it at its next tool call until `resume`. `wait` blocks until the target ends or `timeout` passes, where results do not come to you on their own.

### agent_id

Worker agent ID; leave unset for the stock worker (SUBAGENT_AGENT). Name one of the agents described above only when it fits the job better. Use the full name for a nested agent, e.g. `meta:workflow-creator`.

### background

Where results come to you on their own (the main agent), ignored: calls always return the handles at once. Elsewhere (inside a subagent, or a main agent nothing hands results to): true returns the handles at once while the workers run; false (the default) waits for their result.

### labels

A few words per task, in task order, naming what each worker is for. Its subagent lines, its window, the task tree and the operator's agents view show it; the worker is not sent it.

### handle

A task (t1) or any worker in your tree (t1.2, t7.3), for poll, wait, kill, pause, resume and send. Omit it to use your most recent running task.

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

Seconds wait blocks: omit it to wait until the target ends, 0 to check at once. A waiting subagent gives up its worker slot and takes one again before continuing, which can take longer than the timeout.
