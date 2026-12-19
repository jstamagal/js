# Choosing an agent's tool surface

The surface is the set of tools whose schemas go to the model. js builds it from three things:
- the agent's `agent.yaml` `tools:` chain
- the nearest `tools.yaml`, which supplies tags and bans
- run flags such as `--tools`, `--pi`, `--no-skills` and `--no-mcp`

Code: `js/toolkit/policy.py` (grammar, tags, bans), `js/toolkit/registry.py` (`ToolRegistry.select`, `runnable`, `TurnToolSurface`), `js/persona.py` (agent.yaml validation) and `js/run_assembly.py` (`settle`).

## agent.yaml

agent.yaml sits beside the agent's prompt files: `defaults/agents/<name>/`, `~/.js/etc/agents/<name>/` or `<project>/.js/etc/agents/<name>/`. The nearest layer's directory of a name replaces the lower ones **whole**. A project copy without an `agent.yaml` therefore has no tools and no model, and nothing is merged.

The allowed keys are `model`, `secondary_model`, `reasoning`, `max_tokens`, `sampling`, `tools`, `skills`, `models` and `aliases`. Any other key is a hard error.

```yaml
model: cpa/claude-opus-5-5
reasoning: medium
tools:
  - read:eager
  - write:eager
  - patch:eager
  - shell:eager
  - fs_search:eager
  - skill:eager
  - task:eager
  - kernel:lazy
  - toolbox:lazy
  - "tag:read_only:lazy"   # an intrinsic tag can carry a modifier
  - "*search:lazy"         # glob
  - remove:ban
aliases:                   # canonical -> name the model sees
  shell: Bash
  patch: Edit
```

### Entry grammar: `NAME[:modifier]`

This is js's one grammar for a list of tools. agent.yaml `tools:`, tools.yaml tags, `models:`/`TOOL_PROFILES`, `--tools`, `js init agent -t`, `/tools session` and `python -m js.tooldiag --surface` all parse it with `policy.parse_entry`. Written on one line (`--tools`, `-t`, `/tools session`), entries are separated by commas, spaces or both (`policy.parse_text`).

**Modifier**
- `eager`: the tool is in `tools=` from the first call.
- `lazy`: the tool is only listed in `tool_discovery`'s catalog as `native:<name>` until loaded.
- `ban`: the tool is never available, even by discovery or a skill's `tools:`.
- No modifier: a bare `NAME` means `NAME:eager`, everywhere (`policy.DEFAULT_MODIFIER`).

**Noun**
- A tool name. It is matched case-insensitively against `Tool.name` and its aliases. An agent is no tool: an entry naming one matches nothing.
- A glob containing `*`, `?` or `[`, matched with `fnmatchcase`. Quote it in YAML when it starts with `*`.
- `tag:NAME`. NAME is either a tag defined in tools.yaml, which expands in place, or the intrinsic `read_only` (tools with `read_only=True`: read, pi_read, fs_search, the search tools, jev, skill, who, tasks). Only an intrinsic tag takes a modifier, and a bare `tag:core` expands to that tag's own entries.
- MCP tools need no entry: every configured server's tools are loadable through `tool_discovery` for any agent with a tool list. An entry bans them: `mcp:ban` (every server and the `mcp_*` controls), `ptyd:ban` (one server, by its normalized name), `ptyd__term_start:ban` (one tool), `ptyd__*:ban` (a glob), and `"*:ban"` too. A name that is `eager` or `lazy` lets a server or tool past a broader ban (`[mcp:ban, ptyd:lazy]`). Whether a tool let through is eager or lazy is its server's `MCP_SERVERS` `load` (`lazy` by default; `off` servers exist nowhere), unless the tool's own entry, its server's or a glob over that server's tools says otherwise for this agent (`notebooklm:eager`, `ptyd__term_start:eager`, `ptyd:lazy`); `mcp` and broader globs leave the load alone. There is no `mcp:NAME` noun; write the server or tool name itself. See [mcp.md](mcp.md).
- There is **no `pi:` noun** either. Name `pi_read` and the other Pi tools directly, or use `--pi`.

**Resolution**
1. Named entries and intrinsic tags are checked in order. The first match decides.
2. Globs apply only to tools that no named entry decided.
3. A tool nothing matches is **absent**.

One consequence: in `[tag:read_only:lazy, "*search:ban"]`, `fs_search` ends up lazy, because the intrinsic tag decides it in pass 1 before the glob is looked at.

**No `tools:` key, or `tools: []`:** zero tools. `tools=` is sent as None, and there is no `skill` and no `tool_discovery`. The stock media agents work this way.

### Errors and notices

These are exact strings:
- `tool entry 'read:' is not NAME or NAME:MODIFIER, e.g. read, fetch:lazy, shell:ban, tag:NAME.`
- `modifier must be eager, lazy or ban.`
- `'tag:nope' names no tag in tools.yaml. Known: read_only`
- `tool entry 'tag:core:lazy': only an intrinsic tag takes a modifier.`
- `tool alias 'read' for 'shell' conflicts with 'read'`
- `*** Tool entry 'nosuch:eager' in <where> names no tool; ignored.`, where names the agent.yaml or the run's tool list. This is a warning; the run continues without it.

When you see "matched no tool":
- Check the spelling against the tool table in SKILL.md.
- An entry for an MCP server `MCP_SERVERS` does not hold, or for a tool of one, names nothing.
- An entry naming an agent matches nothing: agents are reached with `task` (the ones under `subagents/`), not as tools.
- `just migrate-agents` drops entries that match nothing.

### `--tools`, `--no-tools`, `--pi`, `--no-skills`, `--no-mcp`

- `--tools LIST` replaces the agent's chain for the run with LIST, read in the grammar above and resolved the same way: `--tools "*:ban, jev"` is jev alone, `--tools "read shell fetch:lazy web*"`, `--tools tag:web`. A bad entry fails the run before any request (`--tools: tool entry 'shell:weird': modifier must be eager, lazy or ban.`), and so does an exact name that matches no tool (`--tools: 'x' matches no tool`). MCP stays on under `--tools` unless LIST bans it: `--tools "jev, mcp:ban"` and `--tools "*:ban, jev"` are jev alone.
- `--no-tools` (also implied by `--chat` and `--you-are`) gives zero tools, with no skills and no MCP.
- `--pi` publishes `pi_read`/`pi_write`/`pi_edit`/`pi_bash` as `read`/`write`/`edit`/`bash` and bans the native read, write, patch and shell. `--pi-strict` gives exactly those four, with no skills and no MCP.
- `--no-skills` prepends `skill:ban` and skips skill discovery. `--no-mcp` drops MCP servers. `--bare` is the slim agent with no envctx, skills or MCP.

### Per-model surfaces: `models:` and `TOOL_PROFILES`

`models:` in agent.yaml and the `TOOL_PROFILES` setting (JSON) hold entries with these keys: `match` (a whole word of the model id), `mode` (`replace`|`prepend`), `tools`, `core`, `prompt`, `sampling` and `reasoning`. A `replace` profile keeps `tag:core` from tools.yaml if that tag exists, and otherwise `skill:eager`. A profile that leaves no tools is ignored with `Tool profile 'x' leaves no tools. Ignored.` Code: `js/model_profiles.py`.

### Per-model bans: `MODEL_POLICY`

`MODEL_POLICY` (JSON, stock `{}`, e.g. `{"qwen": {"ban": ["generate"], "jail_root": "system"}}`) maps a part of the model id, matched ignoring case, to `ban` (tools) and `jail_root` (`full`|`system`, the `-C` root view while `JAIL_ROOT` is `auto`). Every matching key applies. A banned tool is dropped each turn for the model the turn runs (`ToolRegistry.runnable`): it is not offered, not in `tool_discovery`, whatever agent.yaml, a profile or `--tools` says, and a call gets `ERROR: generate is banned for model … by MODEL_POLICY …`. A banned tool that is a `js <command>` (`generate`) is also refused as a shell or pi_bash command: `js generate`, `/path/to/js --home X generate`, after `;`, `&&`, `|`. It is a tripwire, not a wall: `bash -c "js generate"` or `python -m js generate` are not parsed. Subagents and kernel `tools.*` calls follow the model they run on. Code: `js/model_policy.py`.

### Aliases

- `aliases:` in agent.yaml is strict: names must match `[a-zA-Z0-9_-]{1,64}`, and a conflict is an error.
- `TOOL_ALIASES` (JSON) is matched by substring against the model or provider id. The agent's aliases win over it.
- The runtime rewrites names going out (including backticked references in descriptions) and records canonical names in history.
- `tool_discovery` cannot be aliased away.
- Names a proxy has disguised (CLIProxyAPI's `mcp__x__y_…` style) are repaired on the way in (`registry.py`).

## tools.yaml

**Location.** `policy.tools_config_path()` uses `paths.find("tools.yaml")`. The nearest of `~/.js/tools.yaml` and each project `.js/tools.yaml` from the root down **wins whole**, with no merge. Under `.isolate` the home copy is skipped. No `tools.yaml` ships in `defaults/`. A missing file means an empty config. js reads this file and never creates it.

**Keys.** Only `tags` and `ban` are allowed. Anything else gives `<path>: unknown keys bogus. Allowed: tags, ban.`

```yaml
tags:
  core: [skill:eager, read:eager]               # kept by `replace` model profiles
  editor: [read:eager, write:eager, patch:eager]
  hacker: [shell:eager, tag:editor]             # tags may nest; cycles are caught
ban:
  shell: ["rm -rf", "git push*"]                # per tool, lowercased key
  fetch: ["*://internal.example.com/*"]
```

**Bans** are checked before dispatch against every string value in the arguments, recursively and ignoring case.
- A pattern containing glob characters must match a whole string, so `git push*` matches `"git push origin"` but not `"echo git push"`.
- A plain pattern matches as a substring.
- Pi tools inherit their native counterpart's bans: `pi_bash` is checked against `shell`'s.
- Bans also apply to kernel `tools.*` calls and to arguments a hook rewrote.
- Refusal: `ERROR: shell call refused before running: an argument matches ban pattern 'rm -rf' in tools.yaml.`

## Lazy tools and `tool_discovery`

**When it is published.** `tool_discovery` is on the surface whenever any of these exist: a lazy tool, a model-invocable skill (with `skill` selected), or a configured MCP server (eager or lazy) the list does not ban. It is always last in the list. Code: `js/toolkit/discovery.py`, `registry.py` `TurnToolSurface`.

**A short catalog is listed, not searched.** When the catalog's listing (one `- name (id): first sentence` line per entry, plus the names of the MCP servers the list does not ban) fits `discovery.LISTED_CATALOG_MAX` (2048 bytes, about 500 tokens), `tool_discovery`'s own description holds it, so the model loads from the list without searching. The description is part of the published tool list, so it is sent once and stays in the prompt cache. A search of it that finds nothing answers in one line (`No catalog entry matches 'web search'; the whole catalog is listed in tool_discovery's description.`), and an empty query with no MCP server answers that the list is the index. A search that finds something, and every search of an MCP server's tools (which the list names but does not hold), answers as below. The description tells a model whose task needs a tool the list lacks to say so in its answer. A `/tools session` change that alters the catalog sends the new description once as a `<tool_definition>`. A longer catalog (a stock agent with its skills, `*:lazy`) gets the search description and behaviour below. Code: `discovery.catalog_listing`, `listed_answer`, `TurnToolSurface._discovery_tool`, `_listed_answer`.

**Parameters**
- `query`: intent words. An empty query returns a compact index (4 KiB cap) instead of a search.
- `kind`: `native`, `skill` or `mcp`.
- `source`: an exact source filter, for example an MCP server name.
- `offset`: the paging offset (`next_offset` from a truncated result).
- `load`: an exact id.
- `call` and `arguments`: call a loaded tool by name with its arguments; the turn runs it as that tool's own call.

**Search behaviour**
- Searches are BM25 over the name (weighted ×2), the description and the parameter schema. Search results are capped at 8 KiB, descriptions are cut to 160 characters, and a page holds 40 rows.
- Ids look like `native:fetch`, `skill:handoff`, `mcp:files__read_file` and `mcp:mcp_resource_read`.
- Rows of the form `mcp:server:…`, `mcp:server-error:…` and `mcp:collision:…` are status messages and cannot be loaded.

**Loading**
- `{"load":"native:fetch"}` returns `{"id":"native:fetch","loaded":["fetch"]}`. The tool is callable **from the next model call**, because dispatch is frozen for the current response. It does not join `tools=`: the chat's tool list is sent byte for byte the same on every call (a `tool_list:` mark keeps it across launches), so the prompt cache holds. Its definition comes in a `<tool_definition>` block of a `<js-reminder>` message appended before that call, and the model calls it by name or as `tool_discovery {"call":"fetch","arguments":{...}}`, which runs as fetch's own call (schema, bans, hooks, approval). A listed tool whose definition changed is told the same way.
- Calling a catalogued tool before loading it gives `ERROR: fetch is not in the published tool set for this call. Fix: tool_discovery {"load":"native:fetch"} then re-issue on the next model call. Retrying unchanged will fail again.`
- Other refusals: `ERROR: X is not allowed by this agent's tool policy.` (excluded or banned), `ERROR: unknown tool X. Did you mean …?` and `ERROR: no allowed catalog entry with id '…'`.

**Persistence.** The tool list the chat sends is written once as a `tool_list:` mark. The loaded set is written to `session.jsonl` as a `tool_surface:` mark (`js/turn_surface.py` `SurfaceJournal`) and restored at each turn start and on resume. Only ids that current policy still allows are re-added, MCP servers are reconnected, and skill text is not replayed. A new session or `/reset` starts unloaded.

**Workers** resolve their agent's own tool chain and MCP policy. An explicit tool ceiling restricts the chain and disables MCP. A task worker inherits a ceiling only when its parent has one. A swarm member gets a ceiling when its spec explicitly sets `tools`.

## Inspecting a surface

- In the REPL, `/tools` prints the model's tools now; `/tools rules` prints Tool / State / Decided by rows; `/tools show NAME` prints the rendered description and parameter schema the model is sent.
- `/tools session ENTRY...` changes the tools for the rest of the chat and `/tools reset` undoes it. The entries are the grammar above, separated by commas and/or spaces, but they apply **in order on top of the chat's tools now, a later entry winning** (not the chain's names-before-globs resolution): `/tools session *:ban, shell` keeps only shell, `shell, *:ban` keeps nothing. A NAME may be any tool js has, not only the agent's; `NAME:lazy` takes a tool off the surface into the `tool_discovery` catalog (and brings `tool_discovery` back if it was banned); `NAME:ban` takes it off the surface and the catalog; `tag:NAME` applies the tag's entries in turn. It prints `removed:` and `added:` lines for the tools the model is sent, and `lazy, loadable through tool_discovery:` and `no longer loadable through tool_discovery:` lines for the catalog. The change rides in the same `tool_surface:` mark as `operator: {add, lazy, remove}`, so a resumed chat keeps it, and the next user message carries a `tools-now`/`tools-none` reminder that also names the tools removed and added since the model last saw its tools (`tools-removed`, `tools-added`); a change that nets out queues none.
- `/tools edit NAME` edits `~/.js/etc/tool_descriptions/NAME.md` (seeded from the copy js reads) and the live registry reads it again. An edit js cannot build the tool from (a parameter's `### name` section deleted) is saved as `NAME.md.rejected` and the text from before it put back.
- `just tool-bytes [--surface "shell, read"]` prints per-tool description and schema bytes (`js/tooldiag.py`).

## Claude Code → js, with details

| Claude Code | js call shape |
|---|---|
| `Read(file_path, offset, limit)` | `read {"file_path", "start_line", "end_line"}`. `offset`/`limit` and `range:"170-185"` are also accepted |
| `Write(file_path, content)` | `write {"file_path", "content"}`. Needs a prior read or `expected_hash` if the file exists |
| `Edit(file_path, old_string, new_string, replace_all)` | `patch`, same parameter names |
| `MultiEdit(file_path, edits)` | `patch {"file_path", "edits":[{old_string,new_string,replace_all}]}`. All edits apply or none do |
| `Bash(command, timeout, run_in_background)` | `shell {"command", "timeout", "cwd", "env"}`. Long commands return a handle on their own |
| `BashOutput(bash_id)` | `shell {"action":"poll","handle":"N"}` |
| `KillShell(shell_id)` | `shell {"action":"kill","handle":"N"}` |
| `Glob(pattern, path)` | `fs_search {"pattern", "path", "output_mode":"files"}` |
| `Grep(pattern, path, glob, output_mode, -A/-B/-C, -i, type, head_limit, multiline)` | `fs_search`: same names (`before_context`/`after_context`/`context_lines`, `case_insensitive`, `file_type`, `head_limit`, `offset`, `multiline`) |
| `WebFetch(url, prompt)` | `fetch {"url"}` (no prompt; you read the text), or `browse {"url","dump":"markdown"}` |
| `WebSearch(query)` | `exa_search`/`tavily_search`/`serper_search {"query"}` |
| `Task(subagent_type, prompt)` | `task {"agent_id", "tasks":[...]}`, or the agent's own tool `{"tasks":[...]}` |
| `NotebookEdit` | none; `patch` the raw JSON after a ranged `read` |
| `Skill(name)` | `skill {"name"}`, or `tool_discovery {"load":"skill:NAME"}` |
| ToolSearch | `tool_discovery` |
| TodoWrite | none |

To make a Claude-trained model see Claude names, add to agent.yaml:
```yaml
aliases: {read: Read, write: Write, patch: Edit, shell: Bash, fs_search: Grep}
```
