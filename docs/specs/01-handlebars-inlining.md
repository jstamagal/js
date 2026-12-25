# Handlebars for prompt files ("moustache")

**State:** decided in conversation on 2026-11-29. Nothing built.

## Why

js prompt files use three home-grown syntaxes that exist nowhere else, so every agent has to read js's docs or source before it can write one:

| Today | Does |
|---|---|
| `%%CURRENT_DIR%%` | a js value |
| `{{USER}}` | an environment variable |
| `!{sh ...}`, `!{file ...}`, fenced ` ```!python ` | run code or paste a file |

Tool descriptions already use a fourth: `{{#if read}}...{{/if}}` and `{{#unless read}}...{{/unless}}` (`js/toolkit/descriptions.py`). That one is Handlebars syntax, which models know from public code. Prompt files have no conditional at all.

The need that started this: the owner's `JS.md` has a section telling agents to hand work to subagents. Subagents read the same file, so they spawn subagents. A conditional fences it off:

```
{{#unless subagent}}
### Subagents
Hand execution to subagents ...
{{/unless}}
```

## Decision

One syntax, Handlebars, for everything js expands: agent prompt files, env files, `N-user.md` / `N-agent.md`, `JS.md` / `AGENTS.md`, benchmark files, tool descriptions. `%%X%%` goes away.

## The mapping

| What it does | Today | Handlebars |
|---|---|---|
| js value | `%%CURRENT_DIR%%` | `{{CURRENT_DIR}}` |
| the `-p` text | `%%PROMPT%%` | `{{PROMPT}}` |
| environment variable | `{{USER}}` | `{{env.USER}}` |
| paste a file | `!{file ~/.js/etc/custom/machine.md}` | `{{> custom/machine}}` |
| run a command, one line | `!{sh git branch --show-current}` | `{{sh "git branch --show-current"}}` |
| run code, many lines | ` ```!python ` ... ` ``` ` | `{{#python}}` ... `{{/python}}` |
| control words | `%%HALT%%` `%%LOOP%%` `%%PASS%%` | `{{halt}}` `{{loop}}` `{{pass}}` |
| keep it literal | `\!{sh x}` | `\{{sh "x"}}` |
| note never sent to the model | none | `{{! note }}` |
| only when a tool is present | none (tool descriptions: `{{#if read}}`) | `{{#if tool.read}}` ... `{{/if}}` |
| only for a model or family | none | `{{#if model.opus}}` ... `{{/if}}` |
| only in the main agent / only in a subagent | none | `{{#unless subagent}}` ... `{{/unless}}` |
| either / or | none | `{{#if x}}` ... `{{else}}` ... `{{/if}}` |

The same three lines both ways:

```
You are working in %%CURRENT_DIR%% as {{USER}}.
Branch: !{sh git branch --show-current}
!{file %%JS_HOME%%/etc/custom/machine.md}
```
```
You are working in {{CURRENT_DIR}} as {{env.USER}}.
Branch: {{sh "git branch --show-current"}}
{{> custom/machine}}
```

## What can be tested in a condition

In this order of importance:

1. `subagent`: true in a subagent at any depth. Also `depth`.
2. `tool.NAME`: that tool is on this agent's surface.
3. `model.NAME` / a family: the run's model matches (see `03-short-model-names.md` for how names resolve).
4. `mode.repl`, `mode.headless`; `agent.NAME`.
5. `env.NAME`: set and non-empty.

## Implementation: write our own

There is no healthy real-Handlebars library for Python (checked on PyPI 2026-11-29: `pybars3` last released 2019, `pybars4` 2021, `python-handlebars` 0.0.3 in 2024; the maintained ones, `pystache` and `mstache`, are Mustache only, with no `{{#if}}`/`{{else}}`). js has no template library today; the `{{#if}}` in tool descriptions is one regular expression that rejects nesting.

So js gets its own implementation, done properly, covering what agents will assume because they know the real language:

- expressions, dotted names, `{{#if}}`, `{{#unless}}`, `{{else}}`, nesting, `{{! comments }}`, partials `{{> name}}`, the `\{{` escape, block helpers with a body.
- js's own helpers: `sh`, `bash`, `python`, `node`, `c`, `file`, `env`, `halt`, `loop`, `pass`.
- anything not supported (for example `{{#each}}` if it is left out) is an error that names the construct, never silently wrong.

## Rules that must survive

- **Single pass.** Output of a helper or partial is never expanded again. That is the injection guard (`js/promptexpand.py`); a file read at run time can never smuggle in a directive.
- **Code can be switched off** (`INLINE_CODE off`, `--im-a-pussy`): code helpers expand to nothing with a warning; values, env, partials and conditionals still work.
- **A failing helper expands to nothing with a warning**, as today.
- **Message files expand when reached**, the system prompt once at start.

## Open decisions

- **`{{USER}}` changes meaning.** Bare names become js values; environment moves to `{{env.USER}}`. Every existing prompt using `{{HOME}}` needs converting. A migration that rewrites old syntax in place, with a dry run, is part of the job (the owner's home has about 150 agents).
- **Quoting.** `{{sh "..."}}` is awkward for commands with quotes inside; the block form `{{#sh}}...{{/sh}}` takes the command as written. Decide whether the one-line form is kept.
- **`tool.` / `model.` prefixes** were proposed so a tool and a model with the same name cannot collide. Tool descriptions today write bare `{{#if read}}`; decide whether they convert.
- **Partials path.** `{{> custom/machine}}` was sketched as relative to the home's `etc/`. Decide the search order (agent directory, project layer, home, stock).

## What exists that helps

- `js expand` (branch `expand-command`, in `integration`): prints exactly what a prompt expands to, with a per-directive trace. It is the test bench for this change.
- `js/promptexpand.py`: the current expander. `js/toolkit/descriptions.py`: the current `{{#if}}`.
