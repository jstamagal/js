Start subagents. Each works on its task alone, in a fresh context, and its last
message comes back to you; the operator does not see it, so say what matters
from it.

Hand over work you can describe whole and that would take you many calls: a wide
search, an investigation, a build, several independent jobs at once. What one or
two calls of your own would settle, do yourself.

`agent_id` says who does it. Pick by what the job is, and split a job that is
two of these:

{{AGENT_LIST}}

Each entry of `tasks` is one worker, and they run in parallel. A worker reads
only its entry and the instruction files you have too (JS.md, AGENTS.md): write
in it the goal, the paths and error texts, the limits, what done looks like and
what to report. Two workers that change the same files need a copy each.

A result that leaves part of the job open goes back to the worker that wrote
it: `action="send"` continues it with all it knows, on the model and effort it
started on.

Where results come to you on their own, a call returns handles at once and each
result arrives later in a `<js-reminder>`: go on with your work, or end your
turn. Elsewhere the call waits, unless `background=true`. The start line says
which. `action="list"` shows what your workers are doing.

Workers may start workers of their own, within SUBAGENT_DEPTH_MAX levels and
SUBAGENT_TREE_MAX subagents per tree.

A worker runs on the model and effort MODEL_ROLES gives its name, else those its
agent.yaml names, else yours.
<!--if:model_override-->
`model` and `reasoning` override that for this call's workers and every subagent
below them. Set what the operator names. Unasked, leave them out but for this:
- A clear spec that only has to be written well can go to GPT Astra at `high`,
  with every change named in the task and a number for the tests it may write.
- After a try that was too weak, start a new worker one effort up. Do not start
  at xhigh or max.

A worker keeps the model and effort it started on: sent a message on another, it
reads its whole chat again without the cache, at many times the price. For a small
follow-up on another effort, start a new worker with a short brief.
<!--endif-->

<!--parameters-->

### action

`run` (the default) starts a worker per task. `list` shows all your tasks and every worker beneath them. `poll` shows one task or worker by `handle`, and its result once it is done. `send` passes `message` to a worker, or to every running worker of a task; a finished worker answers in a new turn. `kill` stops a task or worker and everything beneath it. `pause` holds one, and everything beneath it, at its next tool call until `resume`. A worker listed `interrupted` was cut off when its js was killed: `resume` continues it and `kill` drops it; `handle="interrupted"` does either to all of them. `wait` blocks until the target ends or `timeout` passes, where results do not come to you on their own.

### agent_id

Who runs the tasks, by its name in the list above. Only `run` needs it.

### background

Where the call would wait for its workers: true returns their handles at once instead. Ignored where results come to you on their own.

### labels

A few words per task, in task order, for the operator's screen. The worker does not get them.

### handle

A task (t1) or any worker in your tree (t1.2, t7.3), for every action but run and list. Omit it for your most recent running task.

### message

What send says to the worker.

### model

Model for these workers and everything they start, as --model takes it; `js --list-models WORD` prints the names.

### reasoning

Effort for these workers and everything they start: minimal, low, medium, high, xhigh or max.

### session_id

A worker's session to continue with one task, in place of a fresh one.

### tasks

The prompts, one worker each.

### detail

For list and poll: add each worker's task, tool calls, latest text and session.

### timeout

Seconds wait blocks: omit it to wait until the target ends, 0 to check at once.
