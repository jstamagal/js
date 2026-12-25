# Agent directories, agent.yaml, names and layers

Code: `js/agent_files.py` (which filenames count), `js/persona.py` (loading,
manifest keys, expansion), `js/paths.py` (`agent_roots`, `agent_dirs`,
`agent_path`, `walk_agent_dirs`, `agent_names`), `js/model_profiles.py`
(`models:`), `js/toolkit/policy.py` (tool entries), `js/run_assembly.py`
(settling a run: model, tools, expansion).

## What an agent is on disk

An agent is a directory. Only these files in it are read (by stem, the name
without `.md`):

| File | Role |
|---|---|
| stem `prompt`, or ending `-prompt` / `_prompt` (`01-prompt.md`, `prompt.md`, `10_prompt.md`; not `10prompt.md`) | system prompt text |
| stem `env`, or ending `-env` / `_env` (`02-env.md`) | system prompt text, left out by `--no-env`, `--chat`, `--you-are`, `--system-prompt-file` |
| `user.md` / `agent.md`, or digits then `-`/`_` then `user`/`agent` (`01-user.md`, `2_agent.md`) | startup exchanges (control-flow.md §1); `notes-user.md` is not one |
| stem `benchmark`, or ending `-benchmark` / `_benchmark` (`01-benchmark.md`) | a `js --bench` case (bench.md); makes the agent a benchmark agent |
| `agent.yaml` | the manifest |

Every other file (`README.md`, `notes.md`, scripts, data) is ignored by the
loader and is a fine place for helper scripts and data used by prompts. Subdirectories are ignored too,
except as nested agents (below).

The system prompt is every `*prompt.md` and `*env.md` file, sorted by
filename, right-stripped and joined with one blank line, then expanded once
(inlining.md). Instruction files (`JS.md`/`AGENTS.md` from the home and the
project chain; not with `--no-agents-md`) go in front of it.

`00-tools.yaml` and YAML frontmatter in a `00*.md` file are the old manifest
formats; they fail the load with a line pointing at `agent.yaml`. Frontmatter in a
`*-benchmark.md` file is still read (`max_tokens`).

## agent.yaml

Optional; without it the agent has no tools, no model pin and no effort.
Exactly these keys (anything else fails:
`unknown key(s) X (allowed: description, kind, model, fallback, reasoning, max_tokens, sampling, tools, models, aliases, subagents, snippets, read_only) in <path>`):

```yaml
description: Summarize one file in five lines.   # one line on what it is for
kind: subagent                # subagent, chat, benchmark or stage
model: cpa/gpt-6.1-terra      # route string, as -m takes it; "inherit" = no pin
reasoning: high               # off|none, minimal, low, medium, high, xhigh, max (any one word passes)
max_tokens: 8000              # default per-call output cap; <= 0 sets none (other layers apply)
sampling:                     # temperature, top_p, top_k, min_p, top_n_sigma,
  temperature: 0.3            # repetition_penalty, presence_penalty, xtc_probability,
                              # xtc_threshold, dry_multiplier, dry_base,
                              # dry_allowed_length, dry_penalty_last_n, dry_sequence_breakers
tools:                        # noun:eager | noun:lazy | noun:ban | tag:NAME
  - read:eager
  - shell:eager
  - task:eager
  - "web_*:lazy"              # globs: quote entries that start with * in YAML
aliases:                      # canonical tool name -> name the model sees
  shell: bash
subagents: [look]             # the agents its task tool may start; unset = all under subagents/
snippets: [subagent-report, subagent-verified]   # files of etc/snippets/ whose text ends the prompt
read_only: true               # keeps only what its tools do without writing; no MCP tool
models:                       # per-model profiles: words matched in the model or provider id,
  - match: [luna, flash]      # first match wins, else the TOOL_PROFILES setting
    tools: [read:eager]       # mode: replace (default; keeps tag:core, else skill:eager, unless core: false) or prepend
    sampling: {temperature: 0.2}
    reasoning: low
    prompt: other-agent       # take another agent's prompt text
fallback: [cpa/gpt-6.1-terra] # what the agent goes on with when its model fails; one model or a list
```

Notes that matter:

- `model:` applies to a **fresh** session when the operator did not pin a
  model: `-m`, a `JS_*` env var and `--extra` always win over it. A resumed
  session comes back on the model its last turn used.
- `fallback:` is what the agent goes on with when its model fails for good, as a
  role's `fallback` does: after the entries of a role that `model:` names, and
  without `model:` behind whatever model the agent gets. A model named for the
  run (`-m`, `/model`, `JS_MODEL`, the task call's) goes without it.
- `reasoning: off` unquoted is YAML `false`; js handles it as `off`.
- `tools:` entries are `NAME` or `NAME:modifier`; a bare `read` is `read:eager`.
  A malformed entry fails the load:
  `<path>: tool entry 'read:' is not NAME or NAME:MODIFIER, e.g. read, fetch:lazy, shell:ban, tag:NAME.`
  An exact-name entry that matches no tool is a notice and is skipped (a
  glob that matches nothing is silent):
  `Tool entry 'nosuchtool:eager' in <agent.yaml> names no tool; ignored.` (worker loads
  say `for agent 'X'`). The same miss on the command line is an error:
  `--tools: 'nosuchtool:eager' matches no tool`.
- Exact names beat globs; within a tier the first match wins; `:ban` removes;
  lazy tools are listed in `tool_discovery` and loaded on demand. Tags come
  from one `tools.yaml`: the nearest project `.js/tools.yaml`, else the
  home's `tools.yaml` (js ships none). `tag:read_only` is built in. The
  js-tools skill covers the tool system in depth.
- `snippets:` is how agents share a line of prompt: each name is
  `etc/snippets/NAME.md`, the home's file before the stock one, appended in the
  order given; one ending in `-env` is left out with the `*-env.md` files.
- `read_only: true` is what makes the stock `look` unable to change anything:
  `shell` runs in a read-only sandbox with no network, `fetch` and `browse`
  refuse what would write, and `kernel`, `edit`, `write`, `task` and MCP are left out.
- No agent is a tool: an entry like `look:eager` "matches no tool". Another
  agent reaches an agent with `task`, and only the agents under
  `subagents/` (`task` with `agent_id` `look` runs `subagents/look`).

## Where agents live, and which one wins

Agent roots, lowest priority first (`paths.agent_roots`):

1. stock: `<js checkout>/defaults/etc/agents/`
2. the home: `<home>/etc/agents/` (`~/.js/agents` is a link to it, made
   when that name is free). Skipped under an isolation border (`.isolate`,
   `--isolate`).
3. each project layer from the repository root (or the isolation border)
   down to the start directory: `<dir>/.js/etc/agents/`

The **nearest root that has the agent wins whole**: a home
`etc/agents/defaultagent/` replaces the stock one entirely; files are not
merged across layers. To change one file of a stock agent, copy the whole
directory; to change one of its snippets, only the snippet. (Stock agents also embed optional per-user sections with
`!{file %%JS_HOME%%/etc/custom/<section>.md}`, empty when the file is
missing: customizing through those files needs no copy.)

Where to create an agent:

| The agent is for | Put it in |
|---|---|
| one project | `<repo>/.js/etc/agents/<name>/` (commit it with the project) |
| you, everywhere | `~/.js/etc/agents/<name>/` |
| everyone who installs js | `defaults/etc/agents/<name>/` in the js repo |

Inside a repository the root is the nearest `.git` (a submodule is lifted
to its superproject) and each `.js/` from it down is a layer. Outside any
repository each `.js/` from the start directory up to, not including,
`$HOME` is a layer; an untracked `.isolate` still borders.

## Names, `-a`, `foo/bar`

`js -a NAME` / `--agent NAME` picks the agent; without it a
saved chat keeps its own, and the `DEFAULT_AGENT` setting (`defaultagent`) picks
a new chat's. Each `/`-separated part must
match `[A-Za-z0-9_-]+`, and `foo/bar/baz` means the directory
`foo/bar/baz/` under a root. Resolution (`paths.agent_dirs`):

- For each root, lowest first, `root/foo/bar/` is a candidate; the highest
  root where it qualifies wins.
- A **top-level** name needs only a directory. A **nested** name needs a
  directory with at least one agent file (`agent.yaml`, a prompt, env,
  exchange or benchmark file as above, or a legacy `00`/`00-*`/`00_*`
  file): a plain folder of other material is not an agent, and does not
  hide a lower layer's agent of that name.
- A directory can be both an agent and a namespace: `fanout/` with its own
  prompt is `js -a fanout`, and `fanout/writer/` is `js -a fanout/writer`.
  The prompt loader reads only files, so the children never leak into the
  parent's prompt.
- A miss lists every place looked:
  `unknown agent 'nope/thing'; searched <stock>/nope/thing, <home>/etc/agents/nope/thing, <repo>/.js/etc/agents/nope/thing`.

`description:` and `kind:` say what an agent is for. The `task` tool's
description lists the agents with a `description:` for delegated work, and
the agent catalog (`js/agent_catalog.py`) reads both for `--list-agents`
and `--verify`, with each agent's problems (no prompt, a `model:` no
`js --list-models` lists, a `tools:` entry that selects nothing, a
`kind: benchmark` with nothing to run, ...). An agent with benchmark files and no
`kind:` is a benchmark by its files.

`js --list-agents [FILTER]` prints the catalog as a table grouped by
namespace (`fanout`, `fanout/judge`, `fanout/writer`, ...): name, kind,
description, and each unhealthy agent's problems under it. FILTER takes
kinds and health words (`subagent,healthy` keeps the agents written to be
delegated to that work); one no agent matches warns and exits 1.
`--json` gives one `{"agents": [...]}` object. `js agents show NAME`
prints one agent (files, model, tools, problems, notes), `js init agent NAME`
makes one in the home. Top-level
directories and symlinks always list; nested ones list when they hold agent
files.

## Flags that shape the prompt

| Flag | Effect |
|---|---|
| `-a`, `--agent NAME` | the agent |
| `--system-prompt TEXT` | replaces the `*prompt.md` files only; env files, exchanges and manifest stay |
| `--system-prompt-file PATH` | the whole system prompt from a file; keeps the agent's tools |
| `--append-system-prompt TEXT` | appended (repeatable) |
| `--you-are [TEXT]` | a model-identity prompt plus TEXT; no agent prompt, no default tools |
| `--chat` | plain chat; optional persona; tools only if asked |
| `--no-env` | leave out `*env.md` |
| `--no-agents-md` | leave out JS.md/AGENTS.md |
| `--tools LIST`, `--no-tools` | choose one: LIST replaces the agent's tools, in agent.yaml's grammar (`"*:ban, jev"`, `read fetch:lazy`, globs, tags; commas or spaces), or no tools |
| `--bare` | the `slim` agent without env context, skills or MCP |
| `--im-a-pussy` | inline code off (`INLINE_CODE off`) |
| `-C DIR` | run in DIR (inline code too) and jail tools to it |
| `js --bench SELECTOR` | benchmark mode: agents, globs, picks (bench.md) |
| `--loop N\|Nm\|Nh` | repeat fresh runs (control-flow.md §3) |
| `--verify [AGENT]` | load and check setup without running prompts |
| `--lock` | an exclusive lock on running this agent |

## Making a new agent, step by step

```sh
cd <repo>                                   # a git repository (git init if needed)
mkdir -p .js/etc/agents/summarize
$EDITOR .js/etc/agents/summarize/01-prompt.md
cat > .js/etc/agents/summarize/agent.yaml <<'EOF'
model: cpa/gpt-5.6-luna
reasoning: low
tools:
  - read:eager
EOF
js agents show summarize                     # it is found
js --verify summarize                       # it loads
js -a summarize -p "Summarize README.md"    # it runs
```

For a family of agents, make a namespace directory (`.js/etc/agents/review/`
holding `review/lead/`, `review/critic/`), give each member its own
`agent.yaml` model and effort, and have them call each other through `task`
with the full id (example 9).
