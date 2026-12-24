---
name: herdr
description: Control Herdr, the terminal workspace manager for coding agents (workspaces, tabs, panes, agents, `herdr agent wait`), from inside a Herdr pane, and drive another js running in a Herdr pane. Use only when the owner mentions Herdr or asks to use it to inspect or control panes or another agent. Needs HERDR_ENV=1.
---

# Herdr

1. Check you run inside Herdr: `test "${HERDR_ENV:-}" = 1`. If not, say so and stop.
2. Run `herdr --skill` and follow what it prints. It is Herdr's own guide for the
   installed version, so it is never stale; this file only adds what is true of js.

## js in Herdr

- js reports itself to Herdr (`js/herdr.py`, setting `HERDR_REPORT`): agent label
  `js`, `working` during the main agent's turn, `idle` between turns, tokens
  `$model` and `$agent`, and the resume command, so a Herdr restart reopens the
  chat in its pane. js never reports `blocked`: it has no approval dialogs.
- A js you start from your shell tool inherits your pane and stays silent
  (`JS_HERDR_REPORTER`); only a js in a pane of its own reports.
- Herdr 0.9.5 `agent start --kind` has no js kind, and `agent prompt` refuses an
  agent it did not detect itself ("not an active named agent"). Drive a js pane
  through the pane surface instead:

```bash
pane=$(herdr pane split --current --direction right --cwd "$PWD" --no-focus | jq -r .result.pane.pane_id)
herdr pane run "$pane" js
# wait until it reports idle, then name it
until [ "$(herdr agent get "$pane" | jq -r .result.agent.agent_status)" = idle ]; do sleep 0.5; done
herdr agent rename "$pane" helper
herdr pane send-text "$pane" "Review the diff in this repo; report findings only."
herdr pane send-keys "$pane" enter
herdr agent wait helper --until working --timeout 20000
herdr agent wait helper --timeout 600000
herdr agent read helper --source recent-unwrapped --lines 120
```

- The owner's plugin `js.launcher` (js's `extras/herdr-plugin/`) adds the actions
  `js.launcher.new` (new chat beside the focused pane) and `js.launcher.pick`
  (js's chat picker there).
