# Agent board

Why: subagents run blind. A worker can't talk to the agent that started it
until its final report, so on Dec 17 a coder edited 143 of the owner's
agent.yaml files, committed to another project and pushed js main, and nobody
saw it until it was over. The board makes every worker visible while it works.

1. A worker posts to a board as it works: milestones, and anything it finds
   that changes the job.
2. The agent that started it gets each post as it lands: at its next tool
   call, or the post wakes it if it is idle.
3. The owner sees every board live: in the `/agents` panel, in one log file he
   can `tail -f`, and with `js board` from any terminal (a `--debug` run prints that
   command when it starts its first subagent).
4. A worker can ask a question and wait, costing nothing while it waits. Its
   parent answers it, or passes it to the owner.
5. js posts some lines itself, so a worker can't leave them out: its model and
   effort at start, commits, pushes, files it changed outside its own folder
   (shell edits included), and a tool it picked up that it didn't start with.
   Catching shell edits is the hard part and must be solved, not skipped: it is
   the line that would have caught the 143-file edit.
6. The model is shown at start and kept when a worker is resumed.
7. Subagents can have `task` again, limited by their agent.yaml `subagents:`
   list. Caps: 12 workers per tree, 2 levels deep.
8. A worker's board opens with the exact brief it was given.
9. The owner can message any worker directly from the agents panel, to answer
   it or steer it.
10. Swarm agents use the same board: one board for task workers and swarm
    agents, the first step toward them being one kind of agent.
11. Only what needs the parent is handed to it: the worker's `post` and
    `ask` and its result; a push and a change to a file outside its own
    places only for a board-style worker (`SUBAGENT_BOARD_LIVE` on).
    Everything else (brief, start, tools picked up, commits and other git
    lines, changes in its own places) is telemetry: on the board log, in
    `js board` and the agents pane, never in the parent's context, so a
    worker's setup wakes no one. Its own places survive a resume, and take in
    the worktree or repository it works in. Its result ends with a digest of
    its telemetry: model and effort, commits, foreign writes, tools picked up.
12. In `js -p` the main agent has a board seat too: `js say "add X"` from
    another terminal reaches it (or `js say t1.2 "..."` a worker) at its next
    tool call, or wakes it while it waits on subagents. No ^C, nothing killed.

Build the smallest thing that does all of this.
