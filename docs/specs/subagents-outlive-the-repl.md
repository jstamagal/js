# Subagents outlive the REPL

A defined job for one coder. Nothing here is built.

## The problem

A subagent started with the `task` tool runs inside the js process that
started it. When that process ends (quit, restart, crash, an upgrade that
needs a restart), every subagent under it stops mid-work and what it had not
yet written is lost.

Consequence seen on 2026-11-29: finished fixes could not be installed for
hours, because installing needs a restart and a restart would have killed the
coders that were still writing other fixes.

## The goal

A subagent is its own process. It keeps running when the REPL that started it
goes away, and a REPL that starts again finds its subagents and carries on
with them.

## Behaviour to deliver

1. **Own process.** Each subagent started by `task` (and by the agent-named
   tools) runs as a separate js process with its own session directory, as it
   has today under `<chat>/agents/<name>-NN/`.
2. **Survives its parent.** Quitting, restarting or crashing the parent does
   not stop it. It finishes its task and writes its result where the parent
   will look.
3. **Reattached on start.** When a chat is resumed, js finds that chat's
   subagents that are still running or that finished while it was away,
   shows them in the task tree and the agents view with their true state, and
   delivers the results that arrived meanwhile exactly once.
4. **Same control.** poll, send, pause, resume and kill work on a reattached
   subagent as on one started in this process, at any depth. Killing a parent
   on purpose still stops its subtree; only the parent *going away* leaves it
   running.
5. **Same screen.** A reattached subagent has its window again, with what it
   printed while detached.
6. **Limits still hold.** SUBAGENT_WORKERS_MAX, the tree and children caps
   and the depth limit count detached subagents too.
7. **No strays.** A way to see every subagent running on the machine and
   which chat owns it, and to stop the ones whose chat is gone for good.
   Nothing is left running that nobody can reach.
8. **Upgrade is safe.** A subagent keeps running the code it started with.
   A restarted parent on newer code can still read its state, deliver its
   result and control it. Where a change makes that impossible, js says so
   and names the subagents affected instead of failing quietly.

## What exists to build on (verify each in the code before relying on it)

- A saved worker session contains its original replies. A background job
  can write one result file for the entire fan-out after applying
  `SUBAGENT_RESULT_SHARE` to individual replies. Foreground jobs return
  the result directly.
- `task` with `session_id` already continues a finished worker's session.
- Swarm members share a bus and run as async tasks on one loop per runner.
  `processes` or `SWARM_PROCESSES` can shard the members across runner
  subprocesses. Automatic sizing uses one runner per 16 members rounded up,
  bounded by CPUs, members and any positive active-slot cap. The launcher
  coordinates runner shutdown. See [the swarm runner](../../js/swarm_run.py).
- Swarm tool contexts default to foreground task calls. With explicit
  `background=true`, a task returns a handle and writes its result to a
  file for poll or wait. Automatic background result delivery is enabled
  for the main REPL agent and eligible `-p` runs. See
  [task dispatch](../../js/toolkit/subagents.py).
- The task tree keeps one record per subagent with a handle (js/toolkit/
  task_jobs.py, task_tree.py on the `integration` branch).
- Steering and results today pass through in-process queues; those are what
  must become something two processes can share (a socket or files under the
  chat directory, with `flock` as js already uses for locks).

## Out of scope

Running subagents on another machine. Changing what a subagent is told or
which agent and model it gets. The screen's look.

## Done means

- A test starts a nested fan-out, kills the parent process hard, starts the
  chat again, and sees every subagent still running or finished, each result
  delivered once, and poll/send/kill working on them.
- A test restarts the parent on a build with a changed record format and gets
  the "says so and names them" behaviour, not a crash.
- The full offline suite passes; `just lint` is clean.
- The coder reports what a subagent process costs to start compared with
  today's in-process start, since this must not make fan-out slow.
