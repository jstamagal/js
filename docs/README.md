# js Documentation

This directory is the operator and technical documentation for `js`.
Root `README.md` is only a launch pad.

## Reading Order

1. [User Guide](user-guide.md): how to run the harness day to day.
2. [Configuration And Sessions](configuration-and-sessions.md): config files and
   precedence, the full key reference, environment variables, the `~/.js`
   layout, session files, reset marks, `/new`, rollback, and compaction.
3. [Inline Directives](inline-directives.md): `{{VAR}}`, `!{sub args}`, and
   ` ```!lang ` fences in system prompts, the subsystems, and the
   `--im-a-pussy` opt-out (code directives run by default).
4. [Technical Guide](technical-guide.md): module map and runtime architecture.
5. [Tool System](tool-system.md): registry, schemas, descriptions, and dispatch.
6. [Tools Reference](tools-reference.md): every built-in tool and what it does.
7. [Subagents](subagents.md): `task`, who may call which agent, parallelism, isolation,
   and what is not implemented.
   [The agent board](board.md): what subagents post while they work, `js board`, `js say`.
8. [Models And Providers](models-and-providers.md): ai-python, proxies, Claude
   name handling, reasoning, output caps, and vision.
9. [Testing And Development](testing-and-development.md): test suite layout and
   verification commands.
10. [Headless JSON Events](headless-json.md): final JSON output and the `js -p --json-stream` event schema.

Also here: [swarm](swarm.md), [prompt text](prompt-text.md), [JS Mark](jsmark.md),
[performance](performance.md), and `specs/`, designs that [the list](../LIST.md) links to.

## What This Project Is

`js` is a single-user terminal LLM harness for a technical power user. It is not
a general SaaS product, and it does not optimize for beginner UX or backward
compatibility. The harness optimizes for:

- Low-friction terminal workflows.
- Explicit settings instead of hidden policy.
- Shell execution through a settable program (`SHELL_PROGRAM`, default bash).
- Rich model-facing tool descriptions.
- Prompt-directory agents.
- Parallel subagent delegation.
- Durable JSONL sessions.
- Append-only summarizing compaction (`/compact`, `js --compact`) with
  cache-usage accounting.

## What This Project Is Not

- It is not a web app.
- It is not a long-term compatibility layer for old tool names.
