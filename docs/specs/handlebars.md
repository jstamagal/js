# Handlebars in prompt files

Built on the branch `handlebars`, not in js yet. There,
`docs/inline-directives.md` is the full description.

## Why

js's prompt files use signs of its own that no model knows from elsewhere, and
they have no conditions. An instruction file that says "hand long jobs to a
subagent" is read by the subagents too, which then start their own. Tool
descriptions already have a small piece of Handlebars (`{{#if read}}`); this
makes it the one way to write all of them.

## What changes

| What it does | Today | Handlebars |
|---|---|---|
| a value of js | `%%CURRENT_DIR%%` | `{{CURRENT_DIR}}` |
| the `-p` text | `%%PROMPT%%` | `{{PROMPT}}` |
| an environment variable | `{{USER}}` | `{{env.USER}}` |
| a file | `!{file notes.md}` | `{{file "notes.md"}}`, or `{{> custom/notes}}` to find it by name |
| a command | `!{sh date}` | `{{sh "date"}}` |
| code of several lines | ` ```!python ` ... ` ``` ` | `{{#python}}` ... `{{/python}}` |
| control words | `%%HALT%%` `%%LOOP%%` `%%PASS%%` | `{{halt}}` `{{loop}}` `{{pass}}` |
| the sign itself, as text | `\!{sh x}` | `\{{sh "x"}}` |
| a note the model never sees | none | `{{! note }}` |
| only in the main agent | none | `{{#unless subagent}}` ... `{{/unless}}` |
| only with a certain tool | none | `{{#if tool.read}}` ... `{{/if}}` |
| only for certain models | none | `{{#if model.claude}}` ... `{{else}}` ... `{{/if}}` |

It holds for agents' prompt and message files, `JS.md`, benchmark files and
tool descriptions. `AGENTS.md` belongs to every tool, so js sends it as it is
written and runs nothing from it.

## A version for each model maker

A folder named `@` and a family, beside the prompt files, holds what models of
that family read in their place:

```text
do/
  01-prompt.md            every other model
  02-env.md               every model
  @claude/01-prompt.md    Claude reads this one
  @gpt/01-prompt.md       GPT reads this one
```

A chat keeps the prompt it began with when its model is changed later. The
stock agents have no such versions yet.

## What stays

- Text is read once. What a command or a file puts in is never read for tags
  again, so nothing it holds can run.
- Code in prompts can be switched off (`INLINE_CODE off`); everything else goes
  on working.
- Code that fails and prints nothing adds nothing, with a warning.

## What it asks of a user

js does not start on a prompt file with the old signs; it names the file, the
line and the command that converts it. `js convert` shows every change and
`js convert --write` makes them, after putting the old files in the archive.
A place it is not sure of is listed and left as it is.
