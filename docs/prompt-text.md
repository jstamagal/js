# Model text

Actual instructions to the model live in `defaults/etc/snippets/<name>.md`.
Copy one to `<home>/etc/snippets/<name>.md` to change it. The home is selected by
`--home`, `JS_HOME`, or `~/.js`; an empty file shadows stock too. A missing
snippet is an error naming it and the searched directories.

`js.snippets.render(name, **values)` resolves the file when used and substitutes
`{{NAME}}` fields once. Replacement values are inserted literally and never
rescanned. This keeps user text or a prior summary from becoming a directive.
Snippet placeholders are separate from the inline directives expanded in agent
prompt files.

They hold the compaction prompts (`compaction-*`), the reminders (`tools-*`,
`subagent-*`, `mode-*` and the like) and the one-off jobs (`commit-task`,
`cleanup-task`, `observer`). Tool parameter descriptions live with each
tool's contract in `defaults/etc/tool_descriptions/`, overridable the same way.
Tool result and error text the model reads lives in its owning Python module;
text shown to the operator lives in `js/messages.py`.
