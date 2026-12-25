# The new stock agent (from `dan`)

**State:** drafted in `~/.js/agents/newjs/` (placeholder name). Not shipped.

`dan` (`~/.js/agents/dan`, prompt at `~/Projects/dan_prompt_notthatdan/01-prompt.md`) is a strong prompt for an agent the owner talks to: it gives reasons instead of rules, splits asking from permission, defines the finished state, and ends every reply on one glyph line (DONE, BLOCKED, ASK, DISAGREE).

`newjs` is that prompt with everything specific to one person and one machine taken out, and a slot at the end of each section that pulls in a personal file when one exists:

```
!{file %%JS_HOME%%/etc/custom/<section>.md}
```

Slots: `machine`, `asking`, `obstacles`, `time`, `instructions`, `end`, `reading`, `disagreeing`, `talking`, `screen`. A missing file adds nothing. This is the same mechanism the stock `defaultagent` uses.

The owner's own text is filed under the section it belongs to in `~/.js/etc/custom/`: `machine.md`, `obstacles.md`, `reading.md`, `talking.md`, `screen.md`.

Open:
- the name;
- `agent.yaml` was copied from `dan`: no `read`, `write`, `fetch` or `browse`, no model;
- "anything holding a port or file the task needs can be stopped" relied on the machine paragraph that was removed;
- the slots become `{{> custom/section}}` under `01-handlebars-inlining.md`.
