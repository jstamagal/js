# Tool System

The tool system is the main contract between the model and the local machine.
Canonical tool names, rich
unambiguous model-facing descriptions, exact edit tools, read-before-write
guards, task parallelism, and provider-specific name handling at the boundary.

## Core Types

`Tool` in `js/toolkit/core.py` contains:

- `name`
- `description`
- `handler`
- JSON-schema-like `params`
- `required`
- `aliases`

`Tool.openai_spec()` returns an OpenAI function-tool schema with
`additionalProperties: false`.

`ToolContext` carries mutable runtime state:

- current working directory
- read/file/tool result limits
- shell output cap
- fetch timeout
- vision flag
- read-before-write paths
- file hashes
- undo snapshots
- search result cache

`call_tool()` filters unknown args, coerces values based on schema type, injects
`context` when the handler accepts it, and calls the handler.

## Registry Assembly

`build_default_registry()` concatenates:

1. filesystem tools (`fs_tools.py`)
2. shell and fetch (`shell.py`, `fetch.py`)
3. web search, docs search and browse (`web_search.py`)
4. jev, terminal session and browser probe tools (`jev.py`, `terminal.py`, `browser.py`)
5. skill and task (`skill.py`, `subagents.py`)
6. wiki tools (`wiki/`)
7. kernel and toolbox tools (`python_kernel.py`, `toolbox.py`)
8. swarm bus tools (`bus_tools.py`)
9. generated agent tools from layered prompt roots

The registry stores canonical names and resolves model-facing aliases case-insensitively.

## Tool Selection: `agent.yaml` and `tools.yaml`

Each agent directory has an `agent.yaml` beside its prompt files:

```yaml
model: cpa/claude-fable-5-1
reasoning: high
tools:
  - tag:code_hacker
  - fetch:lazy
```

An agent can rename a selected tool with an `aliases:` mapping. The key is its
registered name and the value is the name the model sees and calls. Select
tools by their registered names. This agent exposes three tools.

```yaml
tools: [pi_read:eager, pi_edit:eager, shell:eager]
aliases:
  pi_read: read
  pi_edit: edit
  shell: run_command
```

### Pi tool surface

`js --pi` publishes `pi_read`, `pi_bash`, `pi_edit` and `pi_write` as
`read`, `bash`, `edit` and `write`. It replaces the native read, shell, patch
and write tools. Pi edits and writes take js undo snapshots, so an agent that
selects undo can reverse them. The agent keeps its other selected tools,
including lazy tools.
`js --pi-strict` publishes just the four Pi tools. Without either flag an agent
can select the `pi_*` names and choose its own aliases.

Pi read takes a 1-based line `offset` and a line count, `limit`. Pi edit takes `path` and an
`edits` array of `{oldText, newText}` replacements against the original UTF-8 file. An invalid UTF-8 sequence makes
the edit fail before writing.
Pi write takes `path` and `content` and can overwrite a file directly.
Pi bash takes `command` and an optional numeric `timeout` in seconds. It waits
for completion, combines stdout and stderr, and returns the tail plus the
full output path when a command exceeds 2,000 lines or 50 KiB. An explicit
timeout kills the command. The js jail and shell environment policy apply.

The native Python tools track the upstream Pi coding agent at
[8209929](https://github.com/earendil-works/pi/tree/8209929fb553e7a8c91dc0894569f9ec43dd201f/packages/coding-agent/src/core/tools).

### Selection rules

Every `tools:` entry is `NAME` or `NAME:modifier`. NAME is a tool name or a
glob over tool names (quote a glob that starts with `*`: `"*:ban"`). The
modifier is one of:

- `eager`: in the boot surface, published from the first model call
- `lazy`: listed in the `tool_discovery` catalog and loadable from it
- `ban`: not on this agent's surface

A bare `NAME` is `NAME:eager`. This is js's one grammar for a list of tools,
parsed in one place (`js/toolkit/policy.py`): agent.yaml, tools.yaml tags,
`models:` and `TOOL_PROFILES`, and the one-line lists of `js --tools`,
`js init agent -t` and `/tools session`, where entries are separated by commas,
spaces or both. `js --tools "*:ban, jev"` replaces the agent's list with that
one for the run.

The MCP tools (`MCP_SERVERS`) work the other way round: every agent with a
tool list has every configured server's tools, and the `mcp_*` resource and
prompt controls, loadable through `tool_discovery`, whether or not its list
names MCP. The list turns them off with a ban, in the same grammar:

- `mcp:ban`: every server's tools, and the `mcp_*` controls
- `ptyd:ban`: every tool of server `ptyd`, by the server's normalized name (an
  entry that names one of js's own tools does not also name a server called
  the same)
- `ptyd__term_start:ban`: that one tool; `ptyd__*:ban`: a glob over tool names
- `mcp_resource_read:ban`: that one control; a control works only on the
  servers the list does not ban

For an MCP tool the most specific name decides: the tool's own, then its
server's, then `mcp`; only when none names it does the first matching glob.
So `[mcp:ban, ptyd:lazy]` is `ptyd` alone in either order, and `"*:ban"`
bans MCP too unless a name allows it past: `js --tools "*:ban, jev"` is jev
alone. js connects only to the servers the list does not ban. An empty list
is an agent with no tools, and has no MCP tool either.

Whether a tool the list lets through is eager (on the surface from the first
model call) or lazy (loaded through `tool_discovery`) is its server's `load`
in `MCP_SERVERS` (`eager`, `lazy` the default, or `off`, which leaves the
server out of everything). The list changes that for its own agent when the
deciding entry is the tool's own (`ptyd__term_start:eager`), its server's
(`notebooklm:eager`, or a bare `notebooklm`) or a glob over that one
server's tools (`ptyd__*:lazy`). `mcp` and a broader glob (`*:eager`) only
ban or let through, so `mcp:lazy` or `*:eager` leaves every server's `load`
as it is (`McpReach.mode` in `js/toolkit/policy.py`). `/tools session` is the operator's and reaches any tool the
session's host knows.

`tag:NAME` expands the tag's entries in place. Tags are defined in
`~/.js/tools.yaml`:

```yaml
tags:
  code_editor:
    - "*:ban"
    - read:eager
    - write:eager
    - docs_search:lazy
  code_hacker:
    - shell:eager
    - tag:code_editor
ban:                  # argument patterns, refused before dispatch
  shell: ["rm -rf", "git reset --hard"]
  fetch: ["*://www.example.com/*"]
```

`tag:read_only` is intrinsic: it matches every tool whose `read_only` property
is true (tools that write nothing). It takes an optional modifier,
`tag:read_only:lazy`; without one it means eager. A tool that writes only under
some arguments (`fetch` with `save` or a POST,
`browse` with `screenshot`) declares `read_only_when` instead; the tag does not
match it, but dispatch runs its read-only calls in parallel (see Dispatch
Semantics).

Resolution: the first entry that names a tool (its exact name or an intrinsic
tag it carries) decides it. Only when nothing names the tool does the first
matching glob decide. So `"*:ban"` is deny-by-default and a name allows past
it, while two names resolve by position: in `[tavily_search:ban,
tag:read_only]` the ban fires. A tool no entry matches is not on the surface.
js has no built-in policy; the chain is what the files say. `/tools rules` in
the REPL prints every tool with its state and the entry that decided it.

`/tools session ENTRY...` changes the model's tools for the rest of a chat. It
takes the same entries but applies them in order on top of the chat's tools
now, a later entry winning over an earlier one: `/tools session *:ban, shell`
leaves only shell, `/tools session fetch:lazy` moves fetch into the catalog
(bringing `tool_discovery` back if it was banned), `/tools session generate`
adds a tool the agent does not have, `/tools session tag:web` applies the tag's
entries in turn. It prints what was removed, added, made lazy or taken out of the catalog, journals the
change in the session's `tool_surface` mark as `operator: {add, lazy, remove}`
(with the servers of the MCP tools it adds, which a resume connects) so a
resumed chat keeps it, `/cd` included, and tells the model once at its next
message.
`/tools reset` goes back to the agent's own tools.

`tool_discovery` is published only when the surface has lazy tools, skills,
or an MCP server its list does not ban. Its native catalog is exactly the agent's lazy set.

The tool list a chat sends never changes. Its first model call publishes the
surface as it stands (`TurnToolSurface.request_specs`), the session file keeps
those specs in a `tool_list:` mark, and every later call, turn and launch sends
the same bytes, so the tools, the system prompt and every earlier message stay
the provider's cached prefix. A tool that becomes callable afterwards (loaded
through `tool_discovery`, added by `/tools session`, brought by a skill, an MCP
tool that arrived) and a listed tool whose definition changed (a `/tools edit`,
an MCP `list_changed`, a description file changed between launches) reach the
model as `<tool_definition>{"name","description","parameters"}</tool_definition>`
blocks in one `<js-reminder>` user message appended before the next model call
(`TurnToolSurface.definitions_note`, the `tools-defined` snippet). The model
calls such a tool by its name, or through `tool_discovery {"call": NAME,
"arguments": {...}}`, which the turn runs as that tool's own call: its schema,
argument bans, `on tool_call` hooks and approval apply, and the screen shows that
tool (`tool_calls.through_discovery`). Models on OpenAI-shaped wires call only
names their tool list declares, so for them `call` is the way in. A tool taken
off the chat stays in the list and answers an `ERROR`. What the model was told
is read back from the messages, so a compaction that summarizes a definition
away gets it sent again. A surface without `tool_discovery` has no other way to
reach a tool, so there a change of tools publishes the list again.

An entry that is not `NAME` or `NAME:modifier`, an unknown tag, or a tag cycle fails
the agent load with one line. An exact noun that names no tool prints one
`matched no tool; ignoring` line naming the entry.

The `ban:` block is checked before dispatch: a call whose string argument
contains a plain pattern (or matches a glob pattern whole), ignoring case,
returns one `ERROR:` line naming the pattern and runs nothing.

`00-tools.yaml` and `tools:` frontmatter in a `00*.md` file are no longer
read; an agent dir that has one fails to load with a line naming
`agent.yaml`. `just migrate-agents` (dry run; `--apply` to write) converts
them: bare selectors become `NAME:eager`, `reasoning_effort` becomes
`reasoning`, and an entry that matches no tool is dropped and named. An
entry is kept when it is a `tag:` entry, a glob that matches at least one
tool, or a name that is a tool or an agent in the repo prompts, the global
agents dir or a root given on the command line. The same pass drops dead
entries from agents that already have `agent.yaml`.

### Per-model surfaces: `models:` and `TOOL_PROFILES`

An agent can give particular models their own surface. `agent.yaml` takes an
optional `models:` list:

```yaml
tools: [read:eager, write:eager, patch:eager, shell:eager, ...]
models:
  - match: [qwen, gemma]      # string or list
    mode: replace             # replace (default) or prepend
    tools: [shell:eager]
    core: true                # default; false drops the core entries
    prompt: small-coder       # optional: another agent's prompt as the persona
    sampling: {temperature: 0.2}
    reasoning: low
  - match: deepseek
    mode: prepend
    tools: [remove:ban, undo:ban]
```

`match` values name model families (`opus`, `sonnet`, `haiku`, `fable`,
`sol`, `terra`, `astra`, `luna`, `qwen`, …), matched case-insensitively as
whole words of the model id or the provider id: `sol` matches
`cpa/sol:latest` and `gpt-6.1-sol-medium` but not `console`, and `qwen`
matches `Qwen3.6-35B` (a word may carry a version number). The first
matching entry wins. The
`TOOL_PROFILES` setting is a JSON list of entries of the same shape and applies
when the agent has no matching `models:` entry. `--tools` beats both, and both
beat the agent's `tools:`.

- `replace` puts the profile's entries, then the core entries, in place of the
  agent's chain. The core entries are tools.yaml's `core` tag when it defines
  one, otherwise `skill:eager`; `tool_discovery` comes with `skill` because the
  skill catalog publishes it. `core: false` leaves them out.
- `prepend` puts the profile's entries ahead of the agent's chain, so they
  decide every tool they name and the agent's chain decides the rest.
- An entry without `tools:` leaves the chain as it is.
- `prompt:` names an agent (project > global > repo) whose prompt files stand
  in for this agent's persona. `sampling:` sets keys over the agent's;
  `reasoning:` replaces the agent's.
- A profile whose chain would select no tool is ignored, with one notice
  naming its `match`.

The profile is resolved at session start from the model and provider the run
settles on: after agent.yaml `model:`, `--model` and a resumed session's stamp.
A subagent resolves its own from the model it runs on. Switching models with
`/model` keeps the surface the session started with.

## Tool Descriptions

Model-facing descriptions live in:

```text
defaults/tool_descriptions/<tool>.md
```

Descriptions are cut to what the model can act on; `just tool-bytes` shows
what each costs.

The filename must match the registered tool name for core/wiki tools.
Generated agent tools build descriptions at runtime.

These descriptions are not comments. They are model-facing contract text,
explicit about ambiguity and failure modes: when to read first, what the line-number gutter means, how to patch, when to
use `cwd`, how tasks run, and what not to infer.

Tests check description files for registered tools and protect the canonical
surface.

## Canonical Core Surface

```text
read
write
fs_search
remove
patch
undo
shell
fetch
plan
skill
task
```

The registry intentionally exposes only canonical names. Do not add compatibility
aliases for these non-canonical spellings:

```text
fs_read
fs_write
fs_list
semantic_search
cat
grep
```

## Provider-Facing Names

Tool names remain canonical by default. There is no automatic Claude-specific capitalization.

Optional `TOOL_ALIASES` settings map canonical names to model-facing aliases. Each profile contains a `match` string or list of strings and an `aliases` table. Matching is case-insensitive substring matching against the model ID and provider ID. The first matching profile with usable aliases supplies defaults. The agent’s aliases take precedence, and the Pi flags set the four Pi names.

The runtime rewrites outgoing tool schema names and backtick-wrapped tool-name references in descriptions. The active registry resolves aliases back to canonical handlers, and tool-call history records canonical names.

## Dispatch Semantics

The model response stream can contain text and fragmented tool calls. Runtime
aggregation preserves first-seen call order and concatenates argument chunks by
tool call id.

Dispatch rules:

- task calls from one assistant turn run concurrently
- the other calls run in model order under a readers-writer rule, the one
  Codex uses (`codex-rs/core/src/tools/parallel.rs`):
  - a read-only call runs beside the read-only calls next to it, up to
    `PARALLEL_TOOLS_MAX` at once (default 8)
  - a call that is not read-only runs alone: it starts after every earlier
    call has finished, and later calls wait for it
  - so read, read, patch, read runs as [read ∥ read] → patch → read
  - `PARALLEL_TOOLS_MAX 1` runs every call in turn
- results are appended in original tool-call order
- tool result content is capped, per result and then per batch
  (`PARALLEL_RESULTS_MAX` covers the whole batch); a result the batch cap
  clips is spilled whole to a tool-results file its preview names
- ^C starts no queued call; calls already running finish and their results
  are kept (the shell command, kernel cell, search process or generate
  request a running call waits on is interrupted first)
- a tool error repeated `TOOL_ERRORS_MAX` times in a row steers the model off
  it once; a call made the same 3, 5 and 8 times in a row carries a reminder
  in its result; neither ends the turn

A call is read-only when its tool sets `read_only` (`read`, `fs_search`,
`skill`, `jev`, `docs_search`, `exa_search`, `serper_search`,
`tavily_search`, and the swarm `who` and `tasks`), or
when its tool's `read_only_when` accepts its arguments: `fetch` as a GET or HEAD without `save`, `browse` without
`screenshot`. A call that cannot be resolved or parsed is not read-only.

Parallel read-only calls share one `ToolContext`. Its read ledger
(`ToolContext.reads`, a `ReadLedger` in `js/toolkit/reads.py`) holds read
coverage, file hashes and known content behind one lock, and records coverage
per call id: when the runtime clips a read's result, only that call's share is
narrowed (`narrow_to_delivered`), and lines another read of the same file
delivered stay read. The runtime forgets the per-call shares (`settle`) once
the batch cap has run. The same settle records the line reads the batch
delivered whole, by call id and a hash of their text; before the next dispatch
the runtime keeps only those whose text is still in the history
(`keep_shown`), so an
unchanged re-read returns a note naming the earlier call only while that result
is there. Trace and telemetry writes hold one lock, so an exchange prints
whole; spill files are written to a temporary name and renamed.

Inside the `task` tool, multiple task strings also run concurrently.

## MCP Host

An eager server (`"load": "eager"`, or eager for the agent by its tool list)
is connected as the run starts: the REPL's host connects it in the background
as the REPL opens (`/tools` waits for it), and every turn calls
`connect_eager` before its first model call, which connects what is not up
yet and lists its tools. Its tools then ride every model call like native
tools, with no `tool_discovery` load. A server that does not start is named
once in a notice line at the turn's start and is not tried again by that
host's later turns; a discovery tries it again and the catalog carries its
error.

The lazy servers an agent's tool list does not ban (see above) join the turn
surface through the eager canonical `tool_discovery` tool, not by adding every
remote schema at startup. Before an MCP-scoped discovery, no lazy server's
process or HTTP connection is opened, and adding more lazy servers does not
enlarge the emitted tool schemas beyond the fixed discovery schema. Discovery
initializes only the candidates the list does not ban (an exact `source` can
select one); loading `mcp:<server>__<tool>` makes that remote tool callable
from the next model call on, for the rest of the session: its definition comes
in a message (below), not in the tool list. A server whose `load` is
`off` is not in the run's configuration at all.

Under `js -C DIR` a stdio server is started inside the jail, through the same
`jail.wrap` as the shell, kernel and terminal processes: the
jail's mounts and socket guard, the turn's `JAIL_BIND`, `JAIL_HIDE`,
`JAIL_ENV` and root view, the environment a jailed command gets with the
server's `env` on top, its executable and that file's directory bound back
read-only. A server started outside the jail, or under other jail settings,
is started again before it serves another call. A server that does not start
there is off for the run: its catalog entry says `off in this jailed run`
with the reason, in one line. An HTTP server is not js's to start: it runs
where the operator put it, and a jailed agent whose list does not ban it
reaches it over the shared network, like any other listener.

Remote names are normalized and namespaced as
`<normalized_server>__<normalized_tool>`. The agent's tool list applies to
that public name. `notifications/tools/list_changed` marks the catalog dirty; it is
refetched before the next model call, so an already loaded tool's new
definition reaches the model, in a message, before it can call it with it. Tool calls are
non-replayable: transport death can reconnect a later safe list/read/get request,
but never silently duplicates the failed call.

Resources and prompts use the canonical controls listed in
[tools-reference.md](tools-reference.md). MCP clients live for a turn unless a
caller supplies a session-owned host (the REPL's), whose clients are reused
across turns. Loaded names are journaled with the session and restored at each
turn start. Owned hosts close stdio children and streamable-HTTP sessions at
turn end.

Skills can request the discovery surface in frontmatter:

```yaml
---
description: Inspect remote project data
tools:
  - tool_discovery
---
```

A skill names only canonical local tools; remote MCP tools remain dynamically
discovered and loaded by catalog id.

## File Safety

`read` records that a file was read and remembers its hash. `write` and `patch`
require a prior read before changing existing files (`FILE_REQUIRE_READ`); an
exact `patch` whose `old_string` is at least `EDIT_READ_BYPASS_CHARACTERS` long
applies to an unread file. New file creation does not require a prior read.
`patch` matches `old_string` exactly first, then (with `EDIT_FUZZY` on) in a
view that drops trailing whitespace and reads smart quotes, Unicode dashes and
no-break spaces as ASCII; a match found that way is replaced over the original
text, keeping the file's bytes wherever the edit kept `old_string`.

Edit operations snapshot prior state for `undo`:

- existing file bytes
- nonexistence before creating a file
- directory trees before removing a directory

Snapshots are kept in memory and, for a saved session, in a bounded store on
disk (`<state>/<agent>/undo/`, in `js/toolkit/undo.py`), so js restarted on
the session can still `undo`.

## Search

`fs_search` is regex search over ripgrep (`js/toolkit/file_search.py`). It
supports:

- `pattern`
- `path`
- `glob`
- `output_mode`: `files_with_matches` (default), `files`, `content`, `count`
- context lines: `before_context`, `after_context`, `context_lines`
- `show_line_numbers`
- `case_insensitive`
- `file_type`
- `head_limit` and `offset`
- `multiline`

## Shell

`shell` runs the `SHELL_PROGRAM` setting:

- `bash -l -c` by default and `zsh -l -o nonomatch -c` for zsh: login shells,
  so the profile's PATH (ROCm, nix, pnpm) is there. With `SHELL_MANAGED_PATH`
  on, `tools/bin` is put back first after the profile. Other shells run with
  `-c` alone.
- A pipeline exits with its last stage, as in a terminal.

It passes all of js's environment. With `PARANOID_MODE on` it passes only the
`SHELL_ENV_KEEP` names; extra names can then be requested through the `env`
parameter if the parent process has them, and a result names the filtered
variables only when the command references one of them.

stderr goes into the same pipe as stdout, so the output reads in the order it
was written, as in a terminal. A finished result is that output and one last
line, `[exit N, X.Xs]`; a command killed by a signal shows 128+N. A
`killed handle` line opens the result of `action="kill"`, and the
`environment=filtered` line (only with `PARANOID_MODE on`) comes before the
output. The model is not told whether an exit is an answer: the row's state
(`js/toolkit/outcome.py`) reads that from the call's command and
`SHELL_ANSWER_EXITS`.

ANSI is stripped unless `keep_ansi=true`.

The output gets a budget: `SHELL_OUTPUT_MAX`, or less when the result would
otherwise pass `TOOL_RESULT_INLINE_MAX`. The budget counts raw bytes; when
the rendered text is still larger than the inline limit (invalid UTF-8
renders as 3-byte U+FFFD, and the marker adds its own bytes), the budget
shrinks until it fits. Output past it shows its head and its tail, with a
marker between them naming the byte range left out, the total, and the file
holding all of it.

The file is written by the reader thread, not from the clipped text. The
output keeps its first and last `SHELL_OUTPUT_MAX / 2` bytes in memory; once
it passes `SHELL_OUTPUT_MAX`, every byte from the first goes to
`<state>/tool-results/shell-<handle>-<random>-stdout.log` as it arrives, ANSI
and all. Output cut only by the inline limit has its file written when the
result is cut. `read` with a `start_byte` range reaches any byte of it.

A command still running when the call returns hands back its output so far
and a `[still running after Ns: handle N, pid P. …]` line. Each poll or wait
reports the output since the last report, cut the same way, with byte offsets
that count from the start of the output.

## Wiki Tools

Wiki tools live in the default registry even when the active prompt does not
select them.

Defaultagent does not select `wiki_*` by default. To let a normal prompt or
subagent use those tools, add entries to that agent's `agent.yaml`.

## Generated Agent Tools

js generates direct tools for agents in stock `defaults/agents/`, global
`~/.js/etc/agents/` and project `.js/etc/agents/`. A nested agent such as
`meta:workflow-creator` has the tool name `meta__workflow-creator`.
Built-in tools and top-level agents keep their names in a collision. The
nearest layer defining the full agent ID supplies its whole directory.

Direct generated tools take `tasks` (required), and optional `model` and
`reasoning`:

```json
{"tasks":["task text"]}
```

They call the same underlying `task` implementation with the agent id fixed
(`named_agent_tool` in `js/toolkit/subagents.py`; the description is
`defaults/tool_descriptions/named_agent.md`).

## Porting Rules

For another Python project, the behavior to preserve is:

- canonical names only in the public registry
- descriptions as contract text
- `agent.yaml` tool selection
- `Tool` plus `ToolContext` separation
- read-before-write state in context
- patch/multi-patch behavior: exact match first, then the normalised fallback
- undo snapshots
- `SHELL_PROGRAM` shell execution
- task parallelism and child context isolation
- model-facing aliases from the agent, tool mode and model profile
- canonical persisted history
- capped tool results and shell output
