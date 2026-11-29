---
name: js-repo-orientation
description: Map of the js repository (~/js, the owner's Python terminal LLM harness) - load FIRST when you must find where something lives in js and do not know where to look, before opening AGENTS.md, listing docs/ or tests/, or reading the justfile and pyproject to get your bearings. Covers the repo layout, a question-to-file index for every module in js/, js/toolkit/ and js/mcp/, where pre-refactor files (js/tools.py, js/toolkit/meta.py, process_net.py, kernel.py, codex_provider.py, hymem.py, tui.py, activity.py) went, which docs/ pages are stale, the justfile recipes, how to run one test and where the full suite runs, the worktree/PR/merge/`just install` workflow, and beads (`bd`) issues. Points to the sibling js-* skills for depth.
---

# js repository orientation

A map, not a manual. Find the file here, then read the code. **Code outranks
`docs/`**: when they disagree the code is right, and many pages lag behind
(see `references/docs-trust.md`).

## js in five lines

1. A personal terminal LLM harness in Python, one owner, one machine family (yoda, vader, darkstar); no users, no compatibility promises.
2. Modes: the REPL, one-shot `js -p`, pipes, `--json`/`--json-stream`, `--bench`, `--commit`, `--acp`, swarms, and commands `js generate|init|rotate|cleanup|schedule`.
3. A streaming tool-use loop on one asyncio loop over the Vercel AI Python SDK (`ai`). Most tools are sync and run on executor threads; coroutine tools and subagent fan-out run on the loop.
4. Agents are prompt directories (`*.md` + `agent.yaml`). Settings are registered globals (`set NAME value` in jsrc). Stock setup lives in `defaults/`.
5. All state is in one home (`--home` > `$JS_HOME` > `~/.js`), laid out like Unix: `jsrc`, `bin/`, `etc/`, `lib/skills/`, `var/sessions/<project>/<chat>/`, `tmp/`, `home/<agent>/<chat>/`.

## Repository layout

| Path | Holds |
|---|---|
| `js/` | The package: about 170 flat modules, one concern each (index: `references/module-index.md`). |
| `js/toolkit/` | The tools (`fs.py`, `shell.py`, `fetch.py`, `subagents.py`, `python_kernel.py`, …), the registry (`registry.py`), policy (`policy.py`), lazy discovery (`discovery.py`). `wiki/` holds the wiki agents' tools. |
| `js/mcp/` | In-tree MCP client: protocol, transports, the lazy host (`host.py`). |
| `defaults/` | Stock setup shipped in the wheel: `jsrc` (every default value), `agents/`, `skills/`, `tool_descriptions/*.md` (**the model-facing tool contracts**), `snippets/*.md` (text injected into the model's context), `themes/`, `fset`, `help/`, `secret-patterns`, `scaffold/` (`js init` templates), `schedule/`. |
| `docs/` | Guides, references and design records; many partly stale. |
| `tests/` | About 400 flat `test_*.py`, `conftest.py` (hermetic HOME), helpers `turn_driver.py`, `repl_driver.py`, `fixtures/`. |
| `tools/` | `envctx.c` (shell/C environment-context generator for prompts), `wiki` (the `wiki` command router), `bin/` (managed rg/fd/bat/fzf/obscura/aria2c, gitignored). |
| `scripts/` | `test-on.sh`, `cached-test.sh`, `migrate_agents.py`, `rename-settings.py`, `refresh_tool_releases.py`, `stale_names.py`, `derive-forge.py`. |
| `bench/` | `harness/` and `swarm/` (js's own cost, against a fake model), `toolbench/` (tool-use A/B in a Docker sandbox; `results/` gitignored). |
| `AGENTS.md` | House rules (`CLAUDE.md` is a symlink). Read it before changing code. |
| `justfile`, `pyproject.toml`, `uv.lock` | Entry point for every workflow; deps and pytest/ruff config; the lock. |
| `.scratch/`, `.beads/` | Not tracked. `.scratch` is throwaway repro space; `.beads` exists only in `~/js` (the issue DB). |

Which `.js/` layers a run reads: the project root is the nearest `.git` (lifted out of a submodule); each `.js/` from there down to the start directory layers over the home, nearest wins. An untracked `.isolate` marker is a border: nothing above it is read, the home included (`--isolate`/`--no-isolate` force or ignore it). Agents and skills shadow whole directories by name. Code: `js/paths.py` (`project_root`, `project_dirs`, `isolation`, `agent_dirs`, `project_skill_dirs`).

## Jump straight to the file

| Question | Open |
|---|---|
| Is there a flag for X? What does `-x` mean? | `js/command_line.py` |
| How does a run start, which mode runs? | `js/entry.py` -> `js/cli.py` (`main`) |
| Is X a setting, what is its default? | `js/settings.py`, `defaults/jsrc`; per-turn: `js/turn_settings.py` |
| Config layering, `--extra`, env `JS_NAME` | `js/setting_layers.py`, `js/setting_values.py`, `js/config.py` |
| Where does js keep file X? Chat directory layout? | `js/paths.py` (its docstring is the map) |
| How is an agent loaded, what does `agent.yaml` take? | `js/persona.py`, `js/agent_files.py`, `js/model_profiles.py` |
| Why did a tool not load / "matched no tool"? | `js/toolkit/policy.py`, `js/toolkit/registry.py` |
| What a tool tells the model | `defaults/tool_descriptions/<tool>.md` (a home `etc/tool_descriptions/<tool>.md` replaces it; MCP tools take theirs from the server) |
| A tool's implementation | `rg -n '"<tool>"' js/toolkit` (the module is not always named after the tool: `fs_search` is wired in `fs_tools.py`, `kernel` in `python_kernel.py`) |
| `task` / subagents | `js/toolkit/subagents.py`, `subagent_gate.py`, `task_jobs.py` |
| The turn loop, tool dispatch | `js/runtime.py`, `js/turn_call.py`, `js/turn_stream.py`, `js/turn_dispatch.py` |
| A provider, routing, `-u` URL | `js/providers.py`, `js/routing.py`, `js/endpoint_uri.py`, `js/model_client.py` |
| Thinking/reasoning on the wire | `js/stream_protocols.py`, `js/request_params.py`, `js/reasoning.py` |
| Sessions: save, resume, pick | `js/memory.py` (JSONL persistence), `js/session_store.py`, `js/session_picker.py` |
| Compaction | `js/compaction.py`, `js/compaction_summary.py`, `js/microcompact.py` |
| Inline directives in prompts | `js/promptexpand.py` (single-pass: the injection guard) |
| Skills | `js/skills.py`, `js/toolkit/skill.py` |
| REPL slash command `/foo` | `js/repl_*_commands.py` (table in `js/repl_commands.py`) |
| Screen, status bar, how output looks | `js/screen.py`, `js/status_bar.py`, `js/console.py`, `js/fset.py` |
| `-p` output, `--json` | `js/prompt_run.py`, `js/headless.py` |
| The jail (`-C DIR`) | `js/jail.py` |
| A message you saw on screen | `rg -n 'text' js/messages.py`, then `rg -n CONSTANT js` |
| Text the model got that is no prompt or tool result | Usually a snippet, `defaults/snippets/<name>.md`; `rg -n "render\(['\"]<name>" js` finds the caller. Some reminders are built inline: `rg` a phrase of it in `js/` |

Every module, grouped by subsystem: `references/module-index.md`.

## A path you remember is gone

Many common paths were renamed or removed. The ones agents reach for most:

| Old | Now |
|---|---|
| `js/tools.py` | `js/toolkit/registry.py`, `js/toolkit/core.py` |
| `js/toolkit/meta.py` | `js/toolkit/subagents.py` (+ `subagent_gate.py`, `plan.py`, `skill.py`) |
| `js/toolkit/process_net.py` | `js/toolkit/shell.py`, `js/toolkit/fetch.py` |
| `js/toolkit/kernel.py` | `js/toolkit/python_kernel.py` |
| `js/codex_provider.py`, `codex_auth.py`, `xai_auth.py`, `oauth_loopback.py` | Removed (OAuth logins cut); API-key providers in `js/providers.py` |
| `js/hymem.py`, `js/tui.py`, `js/activity.py`, `js/tags.yaml` | Removed, no successor |
| `prompts/` | `defaults/agents/` |
| `docs/hardcoded-behaviour.md`, `docs/ARCHITECTURE.md` | Gone / never existed on main; read `AGENTS.md` "Architecture in one breath" |

Full table with commits, tests and docs: `references/old-names.md`.

## Running and testing

```sh
just                    # list recipes
just sync               # broken env? this is the fix
just run -p "hi"        # this checkout's js; `just run` alone on a terminal = REPL
just lint               # ruff: the gate before "clean"
uv run --extra test --extra browser pytest -q -n0 tests/test_foo.py::test_bar   # one test
just test-on vader      # the full offline suite, on vader (~2 min)
```

- **Pass `-n0` for focused runs.** `pyproject.toml` `addopts` adds `-n logical`, so a bare `pytest`, `just test-file` and the command in AGENTS.md all spawn one worker per core (32 on yoda) even for one test. `just test-file` takes only a path or node and cannot forward `-n0`; call pytest directly.
- **Do not run the full suite on yoda**: the owner works at its screen. `just test-on vader`.
- `just test` replays a cached result when the tree is unchanged; `just test --force` reruns.
- Test helpers import as `from turn_driver import one_turn`, never `from tests.…`.
- Tests pin correctness, never wording or styling. Do not delete, skip or weaken a test to get green.

Details, every recipe, the conftest fixtures: `references/dev-workflow.md`.

## Changing js

1. Worktree, never a branch in `~/js` (the `js` on PATH runs `~/js`'s checkout): `git -C ~/js worktree add ~/.js/home/<agent>/js-<topic> -b <topic>`, then `just sync` in it.
2. `just lint`, focused tests, `just test-on vader`.
3. Commit as John Stamagal <jstamagal@gmail.com>; push the branch; open a PR; a different agent reviews it.
4. Done = merged into main in `~/js`, `git push origin main`, `just install` in `~/js` (it refuses in a worktree).

Also from AGENTS.md: a removed feature is deleted, never aliased; a new setting is registered in `js/settings.py` (UPPER_SNAKE, `_MAX`/`_TIMEOUT`/`_WAIT`/`_FILE`/`_DIR` suffixes, env `JS_NAME`); fix a stale `docs/` page in the change that touches its area.

## Issues are beads

`bd ready`, `bd show <id>` (add `--json` for exact text), `bd create`, `bd close <id>`, `bd sync` after a batch. The DB is `~/js/.beads`; `bd` finds it from any worktree. Never `bd delete` a child id (`js-x.N`). GitHub Issues are not used; `docs/agents/issue-tracker.md` says otherwise and is stale.

## docs/ in one glance

Usable as maps: `user-guide.md`, `technical-guide.md`, `configuration-and-sessions.md`, `models-and-providers.md`, `tool-system.md`, `tools-reference.md`, `subagents.md`, `headless-json.md`, `testing-and-development.md`, `managed-toolkit.md`. Each has known wrong details, mostly paths from before the `etc/`/`var/` home layout. Design records, not references: `mcp-plan.md`, `refactor-plan-settings-and-turn.md`, `sessions-and-home-design.md`, `nonblocking-windows.md`, `generate-media.md`, `*-performance.md`, `compaction-*.md`, `ircii/`. Stale: `docs/agents/issue-tracker.md`, `triage-labels.md`. Page by page with the exact contradictions: `references/docs-trust.md`.

## Common mistakes

- Reading `docs/` and acting on a path or setting it names without checking the code.
- Opening `js/tools.py`, `meta.py`, `process_net.py` from memory. `ls` first.
- Using the pre-layout home: `~/.js/sessions`, `~/.js/toolbox`, `~/.js/work`, `~/.js/logs` are no longer read. Chats are `~/.js/var/sessions/<project>/<chat>/`, saved tools `~/.js/bin/`, workspaces `~/.js/home/<agent>/<chat>/`. (`~/.js/agents` and `~/.js/skills` still work: they are links.)
- Thinking `js/memory.py` is recall memory. It is session JSONL persistence.
- Editing tool behaviour text in Python. The model reads `defaults/tool_descriptions/<tool>.md`.
- `pip install` into `.venv`, or running `.venv/bin/js`. `uv.lock` is the truth: a pip-installed package is in no lock, so no other checkout or box gets it. Add deps with `uv add`, fix the env with `just sync`, run with `just run`.
- Checking out a branch in `~/js`, or running `just install` from a worktree.
- Filing issues on GitHub or in `.scratch/`. Use `bd create`.
- Running `pytest` without `-n0` for a single test, or the full suite on yoda.

## Sibling skills for depth

| Skill | Load it for |
|---|---|
| `js-agents-and-prompts` | Agent directories, `agent.yaml`, prompt files, inline directives, snippets, skills |
| `js-tools` | Tool implementation, registration, descriptions, policy, `tools.yaml`, discovery, MCP |
| `js-sessions-and-history` | Chat directories, `session.jsonl`, resume, picker, compaction, rotate |
| `js-models-and-providers` | Providers, routing, logins, endpoints, sampling, reasoning, model metadata |
| `js-running-and-config` | Flags, modes, jsrc, settings layers, home and project `.js/`, `-p`/JSON |
| `js-runtime-loop` | The turn loop, model calls, streaming, tool dispatch, subagent fan-out |
| `js-repl-screen` | REPL commands, screen, status bar, fset/themes, keys, windows |

## Source map of this skill

| File | Holds |
|---|---|
| `SKILL.md` | This map |
| `references/module-index.md` | Every module in `js/`, `js/toolkit/`, `js/mcp/`, one line each, by subsystem |
| `references/old-names.md` | Removed and renamed paths, with commits, and where the code lives now |
| `references/docs-trust.md` | Every `docs/` page: verdict and the specific doc-vs-code contradictions |
| `references/dev-workflow.md` | Recipes, test layout and fixtures, the change workflow, beads |
