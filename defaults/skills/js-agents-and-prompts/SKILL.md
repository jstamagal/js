---
name: js-agents-and-prompts
description: How js agents are defined, selected, prompted and run, and how to build control flow from them. Agent directories (NN-prompt.md, NN-env.md, N-user.md/N-agent.md exchanges, NN-benchmark.md, agent.yaml keys), layers (defaults/agents, ~/.js/etc/agents, project .js/etc/agents), -a foo:bar names, --list-agents, "matched no tool"; inline directives (!{sh}, ```!bash fences, !{file}, %%VARS%%, {{ENV}}, escapes, single pass, failures); %%PASS%%/%%LOOP%%/%%HALT%%, --loop; --bench; the task tool (model/reasoning choice, handles, poll/wait/send/kill, depth, worker chats), nested js runs, swarm. Load it before writing or editing a js agent or prompt file, before reading js/persona.py, js/promptexpand.py, js/agent_messages.py, js/bench.py or js/toolkit/subagents.py, when a raw %%VAR%% reaches a model or an inline expands to nothing, and whenever you orchestrate several js agents.
paths:
  - agent.yaml
  - "*-prompt.md"
  - "*-env.md"
  - "*-user.md"
  - "*-agent.md"
  - "*-benchmark.md"
  - js/{persona,promptexpand,agent_messages,agent_files,bench,loop_controller,run_assembly,swarm,swarm_run,subagent_windows,supervisor}.py
  - js/toolkit/{subagents,task_jobs,subagent_gate,bus_tools}.py
  - defaults/tool_descriptions/task.md
  - defaults/agents
---

# js agents, prompts, inlining and subagents

An agent is a directory of markdown files and an optional `agent.yaml`. js builds the
system prompt from it, runs its scripted opening turns, expands the inline
code in all of it as each piece is reached, and gives the model a `task`
tool to run other agents. Those pieces compose into pipelines, loops,
fan-outs and supervisors without any workflow language. This file gets you
moving; the references hold the detail:

| Reference | Read it for |
|---|---|
| [references/inlining.md](references/inlining.md) | every directive form, where and when each is expanded, escapes, failure table, variables, craft |
| [references/control-flow.md](references/control-flow.md) | exchanges, control words, `--loop`, nested js runs, task fan-out, handles; named patterns and mistakes |
| [references/examples.md](references/examples.md) | ten complete agents, from one inline to a supervisor and a three-model relay, each run, with what happened |
| [references/subagents.md](references/subagents.md) | the `task` tool contract, model/effort precedence, inheritance, results, handles, worker chats, windows, swarm |
| [references/agents.md](references/agents.md) | files that count, agent.yaml keys, layers, `foo:bar`, tool entries, flags, old names |
| [references/bench.md](references/bench.md) | `--bench`: setup exchange, cases, saved chats, stats files |

## An agent in one screen

```text
<repo>/.js/etc/agents/report/        js -a report        (nested: report/critic/ is js -a report:critic)
  01-prompt.md      system prompt      (*prompt.md, *env.md: sorted, joined, expanded once)
  02-env.md         system prompt      (left out by --no-env)
  01-user.md        turn 1, live       (unpaired user file: the model answers it)
  02-user.md        turn 2, live       (expanded only after turn 1 finished)
  03-user.md        + 03-agent.md: a fabricated pair, no model call
  01-benchmark.md   makes it a --bench agent (cases, not turns)
  agent.yaml        model, reasoning, max_tokens, sampling, tools, models, aliases, skills, secondary_model
  helper.sh         ignored by the loader; call it from inline code
```

```yaml
# agent.yaml
model: cpa/gpt-5.6-luna      # used for a fresh chat unless -m / JS_* / --extra pins one
reasoning: low
tools:
  - read:eager                # noun:eager | noun:lazy | noun:ban | tag:NAME
  - task:eager                # lets it run other agents
```

````markdown
<!-- 01-user.md -->
Operator: %%PROMPT%%

## Facts (computed by js)

```!bash
cd "%%CURRENT_PROJECT_ROOT%%" || { echo "FAILED: no project"; exit 0; }
echo "FILES $(git ls-files | wc -l)"
echo "CHANGED $(git status --porcelain | wc -l)"
```
````

Run it: `js -a report -p "What changed?"`. The block runs, its stdout
replaces it, `%%PROMPT%%` takes the `-p` text, and the model gets one
message with the facts already in it.

## The rules that matter most

1. **Agent files are named by the end of the stem.** `prompt.md`,
   `NN-prompt.md`, `NN_prompt.md` (and the same for `env`) are system text;
   `[NN-]user.md` / `[NN-]agent.md` are exchanges (`agent`, not
   `assistant`); `NN-benchmark.md` are bench cases; everything else in the
   directory is ignored. Only `agent.yaml` is a manifest.
2. **The nearest layer's directory wins whole.** Roots, lowest first:
   `defaults/agents/` < `~/.js/etc/agents/` (also reachable as
   `~/.js/agents`) < each project `.js/etc/agents/` from the repo root down
   to the start directory. Files are never merged across layers. Project
   layers need a git repository (or an `.isolate` marker).
3. **`foo:bar` is the directory `foo/bar/`** under a root; a nested one must
   contain agent files; `foo/` can be an agent and a namespace at once.
4. **Expansion is one pass, left to right.** Output is never re-scanned, so
   one directive cannot generate another, and output containing directive
   syntax is inert.
5. **A one-line backtick span keeps everything in it literal, variables
   included.** `` `%%JS_WORK%%/out.md` `` reaches the model raw, and models
   then create a directory named `%%JS_WORK%%`. Keep variables out of
   backticks.
6. **Only `%%VAR%%` is substituted inside code bodies**; `{{VAR}}` is not.
   Use `$VAR` in the code. `%%VAR%%` is pasted unquoted: assign it once in
   double quotes.
7. **A failing block becomes nothing.** Non-zero exit with no stdout, a
   timeout (`INLINE_CODE_TIMEOUT`, 300 s) or an unknown subsystem expand to
   `""` with a stderr warning, and the run goes on. Print
   `FAILED: <why>` and `exit 0` yourself. There is no `python3` subsystem:
   `python`, `py`, `sh`, `bash`, `node`, `js`, `c`, `env`, `file`.
8. **User files expand when reached**, after the earlier turns finished and
   were saved; the system prompt expands once at the start; `-p` text, REPL
   input and `task` text are never expanded. A resumed chat keeps the
   system prompt it was recorded with (unless an option replaces the
   prompt) and never reruns its exchanges.
9. **`%%PROMPT%%` in any user file consumes the `-p` text.** Otherwise the
   `-p` text is sent as one more turn after the exchanges (an extra model
   call, and an orchestrator may redo its work on it). The check is a raw
   text match on the files, so even a mention inside a longer code span
   counts; attachments (`-f`) always get a final turn.
10. **Control words are `%%PASS%%`, `%%LOOP%%`, `%%HALT%%`, as the last line
    of an expanded user file.** Inline code may print them. PASS skips the
    step; in a `-p` run LOOP reruns the command fresh (unbounded unless you
    count) and HALT ends it; under `--loop`, HALT stops the loop. In the
    REPL, a worker or bench setup they only end the exchanges.
11. **Workers get only their task text.** No parent history, `%%PROMPT%%`
    empty, task text verbatim as a user message, their own `agent.yaml`
    tools. A call with no `agent_id` runs `SUBAGENT_AGENT` (stock `worker`).
    Model, strongest first: the call's `model` (only the main agent's call
    may set it or `reasoning`; elsewhere the call is refused), then the
    worker's `model:` unless `SUBAGENT_INHERIT_MODEL` is on, then the
    parent's. Effort, strongest first: the call's `reasoning`, `/set
    EFFORT`, `-r`, `JS_EFFORT`, the worker's `reasoning:`, else the
    parent's effort.
12. **Whether `task` waits depends on the caller.** The REPL main agent and
    `-p` with `SUBAGENT_WAKE` on (default) always get handles and later
    reminders, and may not `wait`. Workers, and `-p` with
    `JS_SUBAGENT_WAKE=off`, wait unless `background=true`. Script `-p`
    orchestrators with wake off.
13. **Depth limit 2**: main → worker → worker; the deepest worker has no
    tool that starts subagents. A tree (one main-agent call and all below
    it) holds `SUBAGENT_TREE_MAX` (12) subagents and each subagent starts
    `SUBAGENT_CHILDREN_MAX` (2). Nested `js` processes started from inline
    code are new top-level runs.
14. **To continue a finished worker, `run` with `session_id: "<name>-NN"`.**
    `send` reaches running workers; `send` to a finished one currently fails
    with `Not a session name: 'session.jsonl'`.
15. **Worker chats live in the parent's chat**:
    `var/sessions/<project>/<chat>/agents/<agent-id with : as ->-NN/`, nested
    the same way; `%%CURRENT_SESSION%%` of a worker contains `/`.
16. **Inline code is not jailed.** Under `-C DIR` it runs on the host with
    DIR as its working directory; the bubblewrap jail wraps tool commands
    only. Agent files are executable input: read one before running it.

## Choosing the mechanism

| Goal | Mechanism | Example |
|---|---|---|
| hand the model facts | inline code in a prompt or user file | 1 |
| fix an output format | fabricated `N-user.md` + `N-agent.md` | 2 |
| fixed steps, each seeing the last | `01-user.md`, `02-user.md`, ... | 7 |
| check a step for free | code prints `%%PASS%%` when fine, a repair order when not | 3, 6, 7, 8 |
| process a queue until empty | code prints `%%HALT%%`; run with `--loop N` | 3 |
| wait for an outside event | code sleeps, prints `%%LOOP%%`, counts its tries | 4 |
| deterministic fan-out, judging, retries | nested `js -a X -n -q -p ...` in one block | 5 |
| the plan decides which agents run | code prints dispatch lines; model calls `task` | 6 |
| model-written parallel prompts, then a merge | `task` with `tasks: [...]`, then another `task` | 7 |
| long workers you steer or stop | `background=true`, `wait`, `poll`, `send`, `kill` | 8 |
| different models or efforts per role | one agent per role, each with its own `agent.yaml` | 9 |
| a scored suite | `--bench` | 10 |
| peers that message each other | swarm (`python -m js.swarm run SPEC.json`) | subagents.md |

## Variables

`%%JS_HOME%%`, `%%JS_WORK%%` (this chat's workspace,
`<home>/home/<agent>/<chat>/`), `%%CURRENT_DIR%%` (DIR under `-C`),
`%%CURRENT_PROJECT%%`, `%%CURRENT_PROJECT_ROOT%%`, `%%CURRENT_AGENT_DIR%%`,
`%%CURRENT_SESSION%%` (empty when unsaved), `%%CURRENT_SESSION_FULLPATH%%`
(`/dev/null` when unsaved), `%%CURRENT_SESSION_AGENT%%`,
`%%CURRENT_SESSION_MODEL%%`, and in user files `%%PROMPT%%`. Unknown names
stay literal. Inline code also gets `JS_HOME`, `JS_WORK`, `JS_ROOT` (the js
checkout), `JS_SHELL` and the full process environment.

## Common mistakes

- Writing a variable inside backticks (rule 5).
- `!{python3 ...}` (rule 7), `{{HOME}}` in a shell body (rule 6).
- A block that exits non-zero silently, so the model never hears it failed.
- Prose after the block that prints a control word (it is no longer the
  last line).
- Forgetting `%%PROMPT%%`, so the `-p` text becomes a turn that redoes the
  run.
- An orchestrator in `-p` with wake on, whose next user file expects the
  workers to be finished.
- Telling a worker to run a long command without saying to wait: the shell
  tool hands back a handle after `SHELL_WAIT` (30 s) and the worker moves on.
- Setting `task` `model`/`reasoning` without the operator asking; put the
  choice in each agent's `agent.yaml`.
- Expecting `%%PROMPT%%` or the parent's conversation inside a worker.
- Long inline orchestration without raising `INLINE_CODE_TIMEOUT`.
- Copying one file to override a stock agent: the override directory
  replaces the stock one whole.

## Where the code is

| File | Holds |
|---|---|
| `js/agent_files.py` | which filenames are prompt, env, user/agent, benchmark, manifest |
| `js/persona.py` | `load_prompt_spec` (assembly), `load_agent_manifest` (agent.yaml keys), `load_benchmarks`, `expand_agent_text` (variables and env for inline code), `apply_agent_model` |
| `js/promptexpand.py` | the directive scanner, subsystems, single pass, escapes, failure handling, `session_variables` |
| `js/agent_messages.py` | exchanges at conversation start, `%%PROMPT%%`, control words |
| `js/loop_controller.py` | `--loop`, LOOP/HALT exits 75/76, retries and backoff |
| `js/prompt_run.py` | the `-p` run: exchanges, the prompt turn, control exits, draining delivered task results |
| `js/cli.py`, `js/command_line.py` | flags; implicit bench; exchanges as the prompt |
| `js/run_assembly.py` | settling a run: agent model, route, tool surface, prompt expansion, resume |
| `js/paths.py` | `agent_roots`, `agent_dirs`, `agent_path` (`foo:bar`), `walk_agent_dirs`, project chain, isolation, chat and workspace paths |
| `js/bench.py` | `--bench`: setup, cases, fresh dirs, stats |
| `js/toolkit/subagents.py` | `task` and agent-named tools, worker runs, model/effort choice, results, `session_id` |
| `js/toolkit/task_jobs.py` | background jobs, handles, poll/wait/send/kill, reminders, result files |
| `js/toolkit/subagent_gate.py` | `SUBAGENT_WORKERS_MAX` pool |
| `js/toolkit/policy.py`, `js/model_profiles.py` | tool entries and `tools.yaml`; `models:` profiles |
| `js/subagent_windows.py`, `js/supervisor.py`, `js/repl_job_commands.py` | REPL windows, job tracking, `/jobs` |
| `js/swarm.py`, `js/swarm_run.py`, `js/toolkit/bus_tools.py` | swarm bus, runner, bus tools |
| `defaults/tool_descriptions/task.md` | what the model is told about `task` |
| `defaults/agents/` | stock agents (`defaultagent`, `slim`, `commit`, media agents) |
| `defaults/jsrc` | defaults of `INLINE_CODE*`, `SUBAGENT_*`, `LOOP_*`, `BENCH_FRESH_DIR`, `SHELL_WAIT` |

The code outranks `docs/`. Pages that disagree with the code today:
`docs/technical-guide.md` says each benchmark is an "unsaved conversation"
(each case is a saved `bench-*` chat) and shows `!{python3 extract.py ...}`
(no such subsystem); `docs/inline-directives.md` says Python runs with
`python3` (it is js's own interpreter), that the system prompt is expanded
on every resume (a `-p` resume does not expand it, and an ordinary resume
sends the recorded text), and puts the secret-patterns override at
`<home>/secret-patterns` (it is `<home>/etc/secret-patterns`);
`docs/technical-guide.md` also says files such as `01-troop.md` "continue
to supply system text" (only `*-prompt`/`*-env` stems do; the loader skips
the rest); `docs/subagents.md` says the main agent never waits on its workers (with
`SUBAGENT_WAKE` off a `-p` main agent does) and that `send` resumes a
finished worker (it currently fails; rule 14).
