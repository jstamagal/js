---
name: js-tools
description: js tools: tool selection in agent.yaml and tools.yaml (`noun:eager` `noun:lazy` `noun:ban`), lazy `tool_discovery`, read, write and patch edits, shell and kernel jobs and handles, toolbox saved tools, skills (SKILL.md frontmatter, `paths:` reminders), MCP servers, and adding a tool. Load when a tool is missing, refused or misbehaving, or when writing a skill.
paths:
  - js/toolkit/{core,registry,policy,discovery,descriptions,tool_suites,fs,fs_tools,file_search,file_bytes,patch,reads,shell,pi_bash,pi_files,fetch,python_kernel,python_kernel_bridge,python_kernel_client,toolbox,skill}.py
  - js/skills.py
  - js/mcp
  - defaults/tool_descriptions
  - SKILL.md
---

# js tools

js is a Python terminal LLM harness. Its tools are synchronous Python functions in `js/toolkit/`, and they run on executor threads under one event loop. A tool's model-facing contract lives in `defaults/tool_descriptions/<name>.md`, not in code. This skill describes the code as it is. The `docs/` pages lag behind it, so where a doc disagrees, trust the code (see "Stale docs" below).

Deeper references sit beside this file:

| File | Read it for |
|---|---|
| [surface.md](surface.md) | agent.yaml `tools:`, tools.yaml, eager/lazy/ban, `tool_discovery`, aliases, `--tools`/`--pi`, Claude Code → js names |
| [files.md](files.md) | read/write/patch/remove/undo/fs_search/notebook_edit, the read gate and hashes, held content, result caps and spill files |
| [shell-and-net.md](shell-and-net.md) | shell process model, terminal_session, pi_bash, fetch, browse, browser_probe, web search, lsp, jev, managed binaries, `on tool_call` hooks |
| [kernel-toolbox.md](kernel-toolbox.md) | the stateful IPython kernel, `tools.*` bridge, toolbox save/load/history/restore and where files live |
| [skills.md](skills.md) | skill roots across layers, frontmatter keys, how a skill loads, `/skill` |
| [mcp.md](mcp.md) | `MCP_SERVERS`, transports, `server__tool` naming, lazy loading, controls, redaction |
| [envctx.md](envctx.md) | `tools/envctx.c`: what it prints, how `mode=` is decided, build/cache, privacy, wiring |
| [extending.md](extending.md) | adding a tool, changing a description, description templating, tests that pin tools |

## The tools js ships

A stock home registers 58 tools: 43 built-in tools in suites, plus one generated tool per agent directory. `tool_discovery` and the MCP controls are built per turn and are not in the registry. To list the tools yourself:

```sh
cd ~/js && JS_HOME=/tmp/probe .venv/bin/python -c "
from js import paths; from js.toolkit.registry import registry_for_roots
for t in registry_for_roots(paths.agent_roots()).tools: print(t.source, t.name)"
```

| Suite (`Tool.source`) | Tools | Module | Purpose |
|---|---|---|---|
| fs | `read` `write` `patch` `remove` `undo` `fs_search` | `toolkit/fs_tools.py`, `fs.py`, `patch.py`, `file_search.py`, `undo.py` | Files: read text/PDF/image/notebook, gated writes, exact-string edits, trash, per-chat undo, ripgrep search |
| shell | `shell` `fetch` | `toolkit/shell.py`, `toolkit/fetch.py` | Commands with wait-then-handle; HTTP and `file://` with HTML-to-text and streamed `save` |
| search | `exa_search` `tavily_search` `serper_search` `grok_search` `docs_search` `browse` | `toolkit/web_search.py` | Keyed web search, Context7 library docs, JS-rendered page reads (obscura) |
| browser | `browser_probe` | `toolkit/browser.py` | Chromium screenshots, metrics and clicks (Playwright) |
| terminal | `terminal_session` `terminal_snapshot` | `toolkit/terminal.py` | Drive interactive programs in a PTY; PNG of the screen |
| kernel | `kernel` | `toolkit/python_kernel*.py` | Stateful IPython; cells can call other tools as `tools.<name>()` |
| toolbox | `toolbox` | `toolkit/toolbox.py` | Save kernel functions as revisioned files that later sessions load |
| lsp | `lsp` | `toolkit/lsp.py` | diagnostics/definition/references/hover through language servers |
| jev | `jev` | `toolkit/jev.py` | TypeSafe's judgment model: calibrated yes/no, choice and score answers |
| notebook | `notebook_edit` | `toolkit/notebook.py` | Replace, insert or delete `.ipynb` cells by id |
| meta | `plan` `skill` `task` | `toolkit/plan.py`, `skill.py`, `subagents.py` | Plan file, load a skill, run subagents (only the agents under `subagents/`; no agent is a tool) |
| pi | `pi_read` `pi_write` `pi_edit` `pi_bash` | `toolkit/pi_files.py`, `pi_bash.py` | Ports of Pi's four tools, with no read gate. `--pi` publishes them as read/write/edit/bash |
| wiki | `wiki_convert` `wiki_write` `wiki_finish_ingest` | `toolkit/wiki/` | Wiki-agent ingest |
| swarm | `send` `who` `claim` `release` `subscribe` `wake_me` `retire` `recruit` `post_task` `take_task` `finish_task` `tasks` | `toolkit/bus_tools.py` | Message bus. Swarm members get these automatically |
| media | `generate` | `toolkit/generate.py` | Images, video, speech, transcripts, music, sfx through `js generate`'s pipeline; its prompt writers are the agents under `media-agents/` |
| (per turn) | `tool_discovery`; `mcp_resource_*`, `mcp_prompt_*`; remote `server__tool` | `toolkit/discovery.py`, `js/mcp/host.py` | Deferred loading; MCP |

Some tools are only published when something is present:
- `exa_search`, `tavily_search` and `serper_search` are dropped from the surface without `EXA_API_KEY`, `TAVILY_API_KEY` or `SERPER_API_KEY`; `grok_search` without a `cpa` login. `docs_search` works without `CONTEXT7_API_KEY`.
- `kernel` is dropped without `jupyter_client` and `ipykernel`.
- `jev` stays published without `TYPESAFE_API_KEY` and errors when called.
- `browse` needs obscura, `browser_probe` needs Playwright and Chromium, and `lsp` needs a server on PATH. These three only check when called.

## The facts that matter most

1. **The surface is only what `agent.yaml` lists.** Each entry is `NAME` or `NAME:modifier`, where the modifier is `eager`, `lazy` or `ban` and a bare `NAME` means `NAME:eager`. A tool that is not listed is absent. `--tools`, `js init agent -t` and `/tools session` take the same entries. The stock `defaultagent` has no `kernel` or `toolbox`, but the `js init` scaffold has both. The nearest layer's agent directory replaces lower ones whole, so its `agent.yaml` is not merged. See surface.md.
2. **"Tool entry 'X' in <where> names no tool; ignored."** means the noun names no registered tool. The usual causes are a typo, an MCP entry for a server `MCP_SERVERS` does not hold, or an agent name that does not exist on this run's agent roots. Older builds worded this message `tool selector 'X' matched no tool; ignoring`. `--tools` and the library `tools=` turn an unmatched entry into a hard error.
3. **A lazy tool is in `tool_discovery`'s catalog, not in `tools=`.** `tool_discovery {"load":"native:fetch"}` adds it from the next model call on. It cannot be called in the response that loaded it. Loaded ids are journaled into `session.jsonl` and restored each turn and on resume.
4. **Read gate:** `write` (overwrite) and `patch` need an earlier `read` of the file whose hash still matches. For an overwrite, one page anywhere counts. For a patch, every touched line must have been shown, except that an exact `old_string` of at least 24 characters (`EDIT_READ_BYPASS_CHARACTERS`) needs no read. `append` needs no read, and a matching `expected_hash` replaces the read. Reads persist in `<chat>/reads.json`. If the file changed since the read, a displayed diff counts as read. If the diff exceeds the budget, read the listed line spans before retrying a patch. `WRITE_REQUIRE_OVERWRITE` is **off** by default, so `overwrite=true` is not normally needed.
5. **The hash** is `sha256(raw bytes)[:16]`, printed as `(hash H)`.
6. **Caps:** a result over `TOOL_RESULT_INLINE_MAX` (51200) is spilled to `<chat>/tool-results/result-<sha16>.txt`. The model gets a 25600-byte head and a notice naming the exact `read` range to continue from. Everything is clipped at `TOOL_RESULT_MAX` (262144). A batch of parallel results shares `PARALLEL_RESULTS_MAX` (200000). Shell output spills to `<chat>/tool-results/shell-<job>-<hex>-stdout.log`.
7. **shell `timeout` is a wait window, not a kill.** After `SHELL_WAIT` (120 s) the call returns the output so far and a `[still running after Ns: handle N, …]` line. Then use `action=poll|wait|kill` with `handle`, and don't re-run the command. There is no `SHELL_TIMEOUT`. A finished result ends `[exit N, X.Xs]`; a signal-killed shell shows 128+N. The child gets all of js's environment plus `JS_HOME`/`JS_WORK`; only with `PARANOID_MODE on` is it filtered to `SHELL_ENV_KEEP` plus the names in the `env` parameter, and then an `environment=filtered unset=…` line says what was dropped.
8. **kernel `run` waits up to the shorter of `PYTHON_KERNEL_WAIT` (5 s) and the call timeout.** Block with `action="wait", timeout=N`. Toolbox tools are **not** model tools: `toolbox action=load` execs them into the kernel, and you call them inside cells. Saves go to `<home>/bin/.shelves/<project-path-hash>/` (the "shelf") unless the project already has `.js/bin/`, or `scope=global` puts them in `<home>/bin/`.
9. **Skills are discovered from** `defaults/skills/`, then `~/.js/lib/skills/`, then each directory from the repository root down to the cwd (its `.js/lib/skills/`). The nearest layer wins. `.agents/skills` and `.claude/skills` are **not** read. The frontmatter keys js honours are `name`, `description`, `tools`, `disable-model-invocation` and `paths`; others are ignored. A `disable-model-invocation: true` skill is loaded only by the user with `/skill <name>` in the REPL.
10. **MCP** is configured by one JSON jsrc setting, `MCP_SERVERS` (`command`/`args`/`env` or `url`/`headers`). Its tools are always lazy and are named `<server>__<tool>`, with catalog id `mcp:<server>__<tool>`. An agent has one only when its tool list names it (`mcp`, `<server>`, `<server>__<tool>` or a glob); see [mcp.md](mcp.md). An invalid `MCP_SERVERS` is dropped silently at run time; only `js --verify` reports it.
11. **envctx `mode=`** is the `JS_MODE` environment variable verbatim. js sets it to `repl` (`repl.py` `start_repl`) or `headless` (`cli.py` `_run_headless`: `-p`, pipes, `-f`). It is process-global, so subagents of a REPL also say `mode=repl`. `-i`/`--no-shell-history` (or `ENVCTX_HIST=0`) drops the shell history lines.
12. **Parallel calls:** in one response, consecutive `read_only` calls (read, fs_search, the search tools, lsp, jev, skill, and fetch/browse when their arguments write nothing) run together, up to `PARALLEL_TOOLS_MAX` (8). Fan-out calls can overlap these groups. Synchronous writes run in order: `read, read, patch, read` runs as `[read, read]`, `[patch]`, `[read]`.
13. **Hooks:** `on tool_call exec CMD` gets JSON on stdin, and its `arguments` field is a JSON *string*. Exit 0 allows the call, 2 refuses it (first stderr line), 3 rewrites the arguments (stdout is a JSON object). Any other exit lets the call run.

## Common tasks

**Give an agent tools.** Edit `<layer>/etc/agents/<name>/agent.yaml`, or `defaults/agents/<name>/agent.yaml` for stock agents:

```yaml
tools:
  - read:eager
  - write:eager
  - patch:eager
  - shell:eager
  - fs_search:eager
  - kernel:eager
  - toolbox:eager
  - skill:eager
  - task:eager
  - lsp:lazy        # in tool_discovery's catalog until loaded
  - jev:lazy
  - "*search:lazy"  # glob; quote entries that start with *
  - remove:ban
```
Check the result in the REPL with `/tools`, which shows Tool / State / Decided by. For one run, use `js --tools "read, shell, fetch:lazy" -p …`; for the rest of a REPL chat, `/tools session …` with the same entries.

**Ban dangerous arguments.** Put this in `~/.js/tools.yaml`, or in the project's `.js/tools.yaml` (the nearest file wins whole):
```yaml
tags:
  editor: [read:eager, write:eager, patch:eager]
ban:
  shell: ["rm -rf", "git push*"]
```
A matching call is refused before it runs: `ERROR: shell call refused before running: an argument matches ban pattern 'rm -rf' in tools.yaml.`

**Add a tool or change a description.** See extending.md. In short: write a handler plus `Tool(...)` in `js/toolkit/<mod>.py`, write `defaults/tool_descriptions/<name>.md` with a `<!--parameters-->` section and one `### <param>` per parameter, add it to a suite in `build_default_registry` (`js/toolkit/registry.py`), and run `just test-tools`. `just tool-bytes` shows what each description costs.

**Override a description without touching the repo.** Put a file at `~/.js/etc/tool_descriptions/<name>.md`. A project `.js/` copy is not read.

## Claude Code → js

| Claude Code | js |
|---|---|
| Read | `read` |
| Write | `write` |
| Edit / MultiEdit | `patch` (`old_string`/`new_string`, or `edits: [...]`) |
| Bash | `shell` |
| BashOutput / KillShell | `shell` `action="poll"`/`"wait"`/`"kill"`, `handle` |
| Glob | `fs_search` `output_mode="files"`, `pattern` = glob |
| Grep | `fs_search` (ripgrep) |
| LS | `shell` (`ls`, `fd`) |
| WebFetch | `fetch`; `browse` for pages built by JavaScript |
| WebSearch | `exa_search` / `tavily_search` / `serper_search` / `grok_search` |
| Task | `task` |
| NotebookEdit | `notebook_edit` |
| Skill | `skill` |
| ToolSearch | `tool_discovery` |
| TodoWrite | none; `plan` is the nearest |

Dispatch resolves names case-insensitively, so a model saying `Read` or `Task` still works. `Bash`, `Edit`, `Grep` and `Glob` do not resolve unless an alias maps them: an `aliases:` block in agent.yaml or the `TOOL_ALIASES` setting. `--pi` publishes `pi_*` as `read`/`write`/`edit`/`bash`. See surface.md.

## Old file names → where the code is now

| Old path | Now |
|---|---|
| `js/toolkit/meta.py` | `js/toolkit/subagents.py` (task); `plan.py`, `skill.py` |
| `js/toolkit/process_net.py` → `shell_fetch.py` | `js/toolkit/shell.py` (shell) and `js/toolkit/fetch.py` (fetch) |
| `js/toolkit/kernel.py`, `kernel_bridge.py`, `kernel_client.py` | `js/toolkit/python_kernel.py`, `python_kernel_bridge.py`, `python_kernel_client.py` |
| `js/toolkit/search.py` | `js/toolkit/web_search.py` |
| `js/toolkit/tool_descriptions/` (and `stock/`, `slim/`) | `defaults/tool_descriptions/` (one set) |
| `js/toolkit/hymem.py`, `memory_search`, `todo_read`/`todo_write`, `ast_search` | removed |
| `js/toolbox.py`, `.js/toolbox/`, `<config>/toolbox/` | `js/toolkit/toolbox.py`; files in `<home>/bin/` and `.js/bin/` |
| `00-tools.yaml`, `00*.md` frontmatter | `agent.yaml`; convert with `just migrate-agents --apply <agents dir>` (`scripts/migrate_agents.py`, `js/agent_migration.py`) |
| `~/.config/js/agents/…` | `~/.js/etc/agents/…` |
| `js/tools.yaml`, `js/toolkit/tools.yaml`, `defaults/tools.yaml` | none ship; `~/.js/tools.yaml` or `<project>/.js/tools.yaml` |
| `js/tool_surface.py`, `js/tool_catalog.py`, `js/tool_policy.py` | `js/turn_surface.py`, `js/toolkit/registry.py`, `js/toolkit/policy.py` |

## Source map

| File | Holds |
|---|---|
| `js/toolkit/core.py` | `Tool` dataclass, `ToolContext` (cwd, jail, read ledger, undo store, spill dir, kernel session), `call_tool` |
| `js/toolkit/registry.py` | `build_default_registry` (suite order), `ToolRegistry` (select, runnable, dispatch, aliases, cloaked-name repair), `TurnToolSurface` (lazy catalog, load, snapshot/restore) |
| `js/toolkit/policy.py` | the one tool-entry grammar (`parse_entry`, `parse_text`), tags, intrinsic `tag:read_only`, tools.yaml loading, argument bans, `warn_unmatched`, `/tools` table |
| `js/toolkit/discovery.py` | `tool_discovery` schema, BM25 search, catalog rows |
| `js/toolkit/descriptions.py` | loading `<name>.md`, `<!--parameters-->` split, `<!--if:-->` flags |
| `js/toolkit/tool_suites.py` | the Pi compatibility suite and its ban fallbacks |
| `js/turn_surface.py` | `SurfaceJournal`: loaded tools persisted as `tool_surface:` marks |
| `js/model_profiles.py` | per-model `models:`/`TOOL_PROFILES` surfaces |
| `js/tool_calls.py`, `js/tool_args.py`, `js/turn_dispatch.py` | alias rewriting, argument repair/coercion, dispatch, hooks and caps applied |
| `js/result_caps.py`, `js/toolkit/results.py` | inline cap, spill, `PARALLEL_RESULTS_MAX` water-fill |
| `js/toolkit/fs.py`, `fs_tools.py`, `reads.py`, `patch.py`, `undo.py`, `file_search.py`, `file_bytes.py`, `path_hints.py`, `notebook.py` | file tools, read ledger, hashes, undo store, missing-path hints |
| `js/held.py` | held content for failed writes (`from_held`) |
| `js/toolkit/shell.py`, `js/capped_process.py` | shell jobs and handles; capped head/tail capture, spill logs, process-session kill, `kill.log` |
| `js/toolkit/terminal.py`, `pi_bash.py`, `pi_files.py` | PTY sessions; Pi tools |
| `js/toolkit/fetch.py`, `web_search.py`, `browser.py`, `lsp.py`, `jev.py` | network, browser, language server, judgment tools |
| `js/tool_binaries.py`, `js/tool_releases.json`, `scripts/refresh_tool_releases.py` | managed binaries in `tools/bin/` |
| `js/toolkit/python_kernel.py`, `python_kernel_bridge.py`, `python_kernel_client.py`, `js/kernel_display.py` | kernel process, `tools` bridge, in-kernel client, screen render |
| `js/toolkit/toolbox.py`, `toolbox_examples/` | toolbox layers, revisions, save probe, load |
| `js/skills.py`, `js/toolkit/skill.py`, `js/skill_picker.py` | skill discovery and indexing, `skill` tool, `/skills` picker |
| `js/mcp/` (`host.py`, `client.py`, `transports.py`, `protocol.py`, `types.py`, `redaction.py`), `js/mcp_config.py` | MCP |
| `js/hookexec.py`, `js/events.py`, `js/repl_hook_commands.py` | `on tool_call` / `exec` hooks |
| `js/persona.py` | agent.yaml keys and validation; tool entries resolved at load |
| `tools/envctx.c`, `defaults/agents/*/02-env.md` | environment reminder |
| `defaults/tool_descriptions/*.md` | every model-facing contract |
| `js/tooldiag.py` | `just tool-bytes` |

## Stale docs

These `docs/` pages describe older behaviour in places:
- `docs/tool-system.md`, `docs/tools-reference.md` and `docs/configuration-and-sessions.md` say loaded MCP tools last one turn. They last the session.
- The same pages put the undo store at `<state>/<agent>/undo/` and call it bounded. It is in `<chat>/undo/`, and nothing is pruned.
- `docs/tools-reference.md` puts the toolbox at `<config dir>/toolbox/`. It is `<home>/bin/`.
- The same page says a patch fails when `old_string == new_string`. That is a no-op, not an error.
- `docs/mcp-plan.md` (past its banner) is superseded.
- `docs/skills-implementation.md` lists project skill roots only at the cwd. In code they run from the repository root down.

The tool descriptions in `defaults/tool_descriptions/` are kept closest to the code. Read them before docs/.
