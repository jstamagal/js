# Subagents

## A. A namespace of real subagents

**State:** built. Fifteen stock agents live in `defaults/etc/agents/subagents/`, each with `kind: subagent` and a `description:`. `task` runs only agents under `subagents/`, and an agent's `subagents:` list says which ones it may start.

Why a namespace: `--list-agents` gave 150 bare names, the main agent picked `defaultagent` (a large personal persona) for sixteen workers, and they copied it for their helpers.

Still to do: per-family prompts from each vendor's guidance (`02-prompts-per-model-family.md`).

## B. Subagents outlive the REPL

**State:** specified in `subagents-outlive-the-repl.md`; the plan, and how far it is built, is `subagent-processes.md`.

A subagent runs inside the js process that started it, so a restart kills it. On 2026-11-29 finished fixes could not be installed for hours because coders were still running. Goal: each subagent is its own process, survives its parent quitting or crashing, and a restarted chat finds its subagents, shows their true state, delivers results once, and can still poll, steer and stop them.

## C. Built

- every subagent at any depth is a tracked job with a handle; the task tool shows the live tree; kill cascades and reports; pause and resume;
- the `/agents` pane for the human (Ctrl-W a);
- notices name who started a subagent and what for;
- a subagent's kernel output stays in its own window;
- The descendant budget defaults to 12 workers per task tree
  (`SUBAGENT_TREE_MAX`). The main agent's initial fan-out counts toward
  the tree budget and can exceed it. Further starts by workers must fit
  it, including starts that have already finished. Zero disables it. `SUBAGENT_DEPTH_MAX` and the process-wide concurrent
  `SUBAGENT_WORKERS_MAX` are separate limits.

## D. Lessons for whoever orchestrates

- One focused task, or one focused group of tasks, per subagent. Define the job before starting it.
- While a spec is still being worked out, do not start or message a subagent.
- A subagent told "subagents are welcome" will use them: 16 workers became 73 sessions.
- Negative rules and mid-run corrections make the work worse.
