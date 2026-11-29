# Different prompts for different model families

**State:** talked through. Two designs on the table, not decided. Nothing built.

## Why

Subagents should get a prompt written to each vendor's own guidance (Anthropic's for Opus and Fable, OpenAI's for GPT 6.x), because the parent picks the model at launch: the same `coder` ran on Opus for some helpers and on `gpt-6.2-sol` for others today. Separate agents (`coder-claude`, `coder-gpt`) would push the choice onto every parent. So: one agent name, and js chooses the text by the model that actually runs.

The owner wants this universal in js, not a subagent special case, and preferably based on the filesystem.

## What exists today

`agent.yaml` accepts `models:` entries (`js/model_profiles.py`): `match: [opus, fable]` plus any of `prompt:` (another agent whose prompt replaces this one), `tools`, `mode`, `core`, `sampling`, `reasoning`. First match wins. So a per-family prompt is possible today by pointing at another agent.

## Design A: conditionals in the file

With Handlebars in prompt files (`01-handlebars-inlining.md`), one file carries both:

```
{{#if family.claude}} ... {{else}} ... {{/if}}
```

Good for a paragraph that differs. Bad when the whole prompt differs.

## Design B: family directories

A family is a file listing the model-name words in it (stock in `defaults/families/`, overridable in the home):

```
families/claude      claude, opus, fable, sonnet
families/gpt         gpt, sol, astra, terra
```

A family's version of anything is a directory named after it beside the plain files, and it is one more layer with js's existing layer rule (same name replaces, new name adds, empty file removes):

```
coder/
  01-prompt.md             any model with no family match
  02-env.md                shared
  @claude/01-prompt.md     replaces slot 01 for the claude family
  @gpt/01-prompt.md        replaces slot 01 for the gpt family
```

The same shape wherever js reads text: `tool_descriptions/@gpt/shell.md`, `@claude/JS.md`. The `@` keeps a family layer from being read as a child agent (`foo:bar`).

Likely answer: both. Conditionals for small differences, a family directory when the whole file differs.

## How another harness does it (read 2026-11-29)

opencode v2.4.2, `packages/core/src/plugin/optimize.ts`: hardcoded substring tests on the model id only.

| Family | Matches when the id contains | How applied |
|---|---|---|
| GPT 6.2 | `gpt-6.2`, `gpt-6-2`, `gpt-62`, `gpt-latest`, `gpt-sol-latest`, `gpt-astra-latest`, `gpt-terra-latest` | replaces the base prompt |
| GPT Astra | `gpt` and `astra` | replaces |
| GPT, other | `gpt` | replaces |
| Claude | `claude` | appended to the base (2 lines) |
| Kimi / Trinity / Muse | `kimi` / `trinity` / `muse` | replaces |

Lessons: versions are families too (GPT 6.2 differs from older GPT); there are two modes, replace and append; and their own note says every base change must be hand-copied into each override. Design B's shared files avoid that last one.

## Open decisions

- Family names by vendor (`claude`, `gpt`) or finer (`gpt-6.2`), and how a version narrows a family.
- On a mid-chat `/model` switch: swap the prompt at once, or keep the one the chat started with (a chat's system prompt is fixed today).
- Whether `models:` in `agent.yaml` stays once this exists.
- The vendor guidance has not been read yet. Anthropic's page was saved (`platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices`); OpenAI's GPT-6 guides were found by search, not read.
