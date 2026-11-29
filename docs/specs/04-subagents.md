# Subagents

## A. A namespace of real subagents

**State:** six written by hand on 2026-11-29 in `~/.js/agents/subagents/`. One prompt each. Not split by model family.

`subagents:reader`, `subagents:coder`, `subagents:reviewer`, `subagents:research`, `subagents:triage`, `subagents:writer`. Each prompt is addressed to a parent agent and ends with what to hand back. None has the `task` tool, so none can spawn. All pin `model: cpa/claude-opus-5-5` (the owner said to leave the pin; it should become `model: opus` once short names exist).

Why a namespace: `--list-agents` gave 150 bare names, the main agent picked `defaultagent` (a large personal persona) for sixteen workers, and they copied it for their helpers. Also found: the agent 22 others list as the tool `research` is a persona that talks to the human; the real research subagent was `research2`.

Still to do:
- per-family prompts from each vendor's guidance (`02-prompts-per-model-family.md`);
- `kind: subagent` and a `description:` on each (keys added by branch `agent-catalog`);
- the branch `subagent-defaults` adds a stock lean agent `worker` as the default for a `task` call that names no agent; decide how the six sit beside it.

## B. Subagents outlive the REPL

**State:** specified, not built. Full text: `subagents-outlive-the-repl.md` in this directory.

A subagent runs inside the js process that started it, so a restart kills it. On 2026-11-29 finished fixes could not be installed for hours because coders were still running. Goal: each subagent is its own process, survives its parent quitting or crashing, and a restarted chat finds its subagents, shows their true state, delivers results once, and can still poll, steer and stop them.

## C. Built today, on branches (see `09-go-live.md`)

- every subagent at any depth is a tracked job with a handle; the task tool shows the live tree; kill cascades and reports; pause and resume;
- the `/agents` pane for the human (Ctrl-W a);
- notices name who started a subagent and what for;
- a subagent's kernel output stays in its own window;
- Descendant budgets default to 12 workers per task tree
  (`SUBAGENT_TREE_MAX`) and 2 starts over each subagent's run
  (`SUBAGENT_CHILDREN_MAX`). The main agent's initial fan-out counts toward
  the tree budget and can exceed it. Further starts by workers must fit
  both budgets, including starts that have already finished. Zero disables
  either budget. `SUBAGENT_DEPTH_MAX` and the process-wide concurrent
  `SUBAGENT_WORKERS_MAX` are separate limits.

## D. Lessons for whoever orchestrates

- One focused task, or one focused group of tasks, per subagent. Define the job before starting it.
- While a spec is still being worked out, do not start or message a subagent.
- A subagent told "subagents are welcome" will use them: 16 workers became 73 sessions.
- Negative rules and mid-run corrections make the work worse.
