# The orchestrator stays on top of its subagents

The list below describes the existing task controls and the proposed changes
to how the main agent uses them.

## The rule

Main REPL task calls run in the background. The main agent keeps track of
each worker, looks at work in progress, and checks a finished job against
the files before accepting it.

Watching is not messaging. Reading a worker's directory, diff and tests does
not disturb it. Sending it a message does.

## What js does today, and the fix

1. **The current task description discourages polling in a loop.** It
   already points to `task list` for status. Clarify that the main agent
   should check in on running work at intervals and review results as they
   arrive. Results can arrive automatically while the main agent does other
   work.

2. **A result includes the worker's report, plus js's task summary and
   saved-result path when available.** Proposed evidence for coding tasks: have js gather
   the worktree and branch, commits made, files changed with line counts,
   uncommitted files left behind, and the last test and lint commands the
   worker ran with their exit codes. Use those details to find and check the
   work before accepting the report.

3. **Task status already shows the live tree, elapsed time, current activity
   and token use.** `task list` and `task poll` show it by handle.
   `detail=true` adds the brief, recent tool calls, latest text and session.
   The human can also use the agents pane. Add time since the last tool call,
   recently touched files and commits so far to make stalled work easier to
   spot.

4. **`send` has no per-worker count or cap today.** Proposed:
   `SUBAGENT_SEND_MAX` sets the maximum number of messages accepted per
   worker run. Each accepted delivery counts once for its recipient,
   including deliveries through a task handle that broadcasts to multiple
   workers. Report each recipient's count in the result. When a worker has
   reached the cap, refuse delivery to that worker, report the reason and
   suggest restating the job as a new task. The limit applies to the worker
   run, so a new task has a fresh count.

5. **`task run` already accepts an omitted agent name and has a configured
   default.** The proposed schema improvement lists each allowed agent with
   its one-line description and excludes agents marked for main chats from
   worker selection.

6. **Shared instructions can encourage workers to delegate.** The current
   runtime already enforces depth, concurrency, tree and per-worker budgets
   (see [subagent budgets](docs/specs/04-subagents.md)).
   Proposed: hide main-agent sections of JS.md from subagents
   (`{{#unless subagent}}`, `docs/specs/01-handlebars-inlining.md`) and omit
   `task` from a worker's default tool surface.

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

9. **A finished result can use a large part of the main agent's context.**
   A background job can save one result file for its entire fan-out.
   `SUBAGENT_RESULT_SHARE` can clip individual replies before that file is
   written, and automatic delivery can shorten the result again. Read the
   worker’s own saved session for its original reply when available. Proposed: put the evidence from item 2 and the first lines of
   the report in the delivered result so the main agent can follow up.

10. **Ending the chat kills every subagent** (they live in the REPL process),
    so a slow, bloated chat cannot be closed while work is running. Fix:
    `docs/specs/subagents-outlive-the-repl.md`.

## Done means

- A main agent given three jobs to fan out, with one worker made to write
  wrong code and report success, uses the evidence to find and verify the
  actual change, then flags the incorrect result without being prompted.
- After a compaction, the main agent can still say what every task was for
  and which results it has not reviewed.
- With `SUBAGENT_SEND_MAX=9`, the first nine deliveries to a worker in one
  run are accepted and report their counts. The tenth attempt is refused with
  the reason, and the worker receives no tenth message.
