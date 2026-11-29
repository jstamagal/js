# The orchestrator stays on top of its subagents

Nothing here is built. Each row is something js does today that pushes the
main agent to launch work and stop watching it, and what js should do instead.

## The rule

`task` no longer blocks. That changed how the main agent gets a result. It did
not change the main agent's job: it knows at all times what each of its
subagents is doing, it looks at their work while they run, and it checks a
finished job against the files before it says the job is good.

Watching is not messaging. Reading a worker's directory, diff and tests does
not disturb it. Sending it a message does.

## What js does today, and the fix

1. **The `task` description says: do not wait, do not poll, end your turn, the
   result comes to you.** Written when `task` stopped blocking; it reads as
   "launch and forget". Fix: reword it. Not blocking means the main agent is
   free to work and to watch. It says: look at each running worker's work at
   intervals, and review each result when it lands.

2. **A result is only the worker's own written report.** No diff, no test
   output, nothing to check it against, so the report gets relayed as fact.
   Fix: a finished task's result carries evidence js gathered itself: the
   worktree and branch, commits made, files changed with line counts,
   uncommitted files left behind, and the last test and lint commands the
   worker ran with their exit codes.

3. **Nothing shows what a worker is doing mid-run** short of digging in its
   directory. Fix: `task poll` (and the agents pane) shows, per worker, time
   since its last tool call, files touched in the last few minutes, commits so
   far, and tokens spent. A worker that has gone quiet or is burning tokens
   without writing is visible at a glance.

4. **`send` is free and unlimited.** Nothing says "this is your ninth message
   to this worker", so corrections drip in and the worker's work gets worse.
   Fix: every `send` result states the count of messages already sent to that
   worker in this run. Past a settable count (`SUBAGENT_SEND_MAX`) the result
   says to stop and restate the job as a new task instead.

5. **An agent name is required and the list has no descriptions**, so the
   orchestrator picks `defaultagent`. Fix: the `task` schema lists each
   allowed agent with its one-line description, and an agent marked as a main
   agent cannot be picked as a worker.

6. **Subagents read the main agent's instructions**, including "hand work to
   subagents", so sixteen workers became seventy-three sessions. Fix: sections
   of JS.md that are for the main agent are hidden from subagents
   (`{{#unless subagent}}`, `docs/specs/01-handlebars-inlining.md`), and a worker's default tool surface has
   no `task`.

7. **Every lookup the orchestrator makes is printed on the owner's screen**,
   so it stops looking. Fix: `task list` and `task poll` draw as one row
   (branch `quiet-bookkeeping`).

8. **The main agent has no notebook.** No list of what it launched, what each
   job was for, what "done" was to be, and what it promised to check, so it
   forgets its own promises. Fix: js keeps that record per chat itself, one
   entry per task: the brief, the stated done condition, the worker, its
   state, and "reviewed: yes/no, by whom". It survives compaction and is
   injected after one. A task whose result arrived and is not marked reviewed
   is listed to the main agent until it is.

9. **A finished report lands in the main agent's context whole**, thousands of
   words at once, and gets skimmed. Fix: the result that is delivered is the
   evidence block from item 2 plus the first lines of the report; the full
   report is the file it already is.

10. **Ending the chat kills every subagent** (they live in the REPL process),
    so a slow, bloated chat cannot be closed while work is running. Fix:
    `docs/specs/subagents-outlive-the-repl.md`.

## Done means

- A main agent given three jobs to fan out, with one worker made to write
  wrong code and report success, catches it from the evidence block without
  being told to look.
- After a compaction, the main agent can still say what every task was for
  and which results it has not reviewed.
- The tenth `send` to one worker is refused with the reason.
