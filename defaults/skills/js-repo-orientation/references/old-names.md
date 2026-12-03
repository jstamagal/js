# Old file names -> where the code lives now

Agents keep opening paths that are gone; their training, old session logs and
stale docs name them. Before opening a path from memory, `ls` it. When it is
gone, this table says where the code went. For a path not listed:

```sh
git log --all --diff-filter=D --format='%h %cs %s' -- js/oldname.py   # when and why it went
git log --follow -M --name-status --format='%h %s' -- js/oldname.py | head  # renames
git show <hash>^:js/oldname.py | head -60                              # what it held
```

"Removed" means the feature was deleted outright: the owner removes features
rather than keeping them behind aliases, so there is nothing to port.
"Never on main" means the path has no history in this repository at all (it
existed only on an abandoned branch or another checkout); the right column is
the current code for the same concern, not a rename.

## Source files

| Old path | What it held | Fate | Lives now in |
|---|---|---|---|
| `js/tools.py` | Facade over tool lookup, selection, invocation, schema export | Deleted `551ff905` (2026-09-28) | `js/toolkit/registry.py` (`stock_registry()`, `ToolRegistry.resolve/select/openai_specs/names`), `js/toolkit/core.py` (`call_tool()`), `js/toolkit/__init__.py` (`STOCK_CONTEXT`) |
| `js/toolkit/meta.py` | `task`, named-agent tools, fan-out and worker gate, `plan`, `skill` | Renamed `305b7161` (2026-11-16) | `js/toolkit/subagents.py` (`task()`; `named_agent_tool()` was removed with agent tools), `js/toolkit/subagent_gate.py` (`SubagentGate`, `lend_slot()`), `js/toolkit/task_jobs.py`, `js/toolkit/plan.py`, `js/toolkit/skill.py` |
| `js/toolkit/process_net.py` | Shell, background jobs, live output; fetch and downloads | Renamed to `shell_fetch.py` `237d1d73`, then split | `js/toolkit/shell.py` (`shell()`, `live_tail()`), `js/toolkit/fetch.py` (`fetch()`) |
| `js/toolkit/kernel.py` | The IPython `kernel` tool | Renamed `d194f4e3` (2026-11-16) | `js/toolkit/python_kernel.py` (`kernel()`, `KernelSession`), bridge in `python_kernel_bridge.py` / `python_kernel_client.py`, drawing in `js/kernel_display.py` |
| `js/codex_provider.py` | ChatGPT-OAuth Codex provider | Removed `74d43ddd` (2026-11-16, "Remove Codex and xAI OAuth logins") | Nothing. `custom_responses` in `js/providers.py` is a Responses-wire provider, not a Codex login |
| `js/codex_auth.py` | Codex browser/device login and token refresh | Removed `74d43ddd` | Nothing. API-key logins: `js/login_cli.py`, `js/logins.py`, `js/login_defaults.py` |
| `js/xai_auth.py` | xAI subscription OAuth | Removed `74d43ddd` | Nothing. The `xai` API-key provider (`XAI_API_KEY`) is in `js/providers.py` |
| `js/oauth_loopback.py` | Local OAuth callback listener | Removed `74d43ddd` | Nothing |
| `js/hymem.py` | Hy-Memory client (memory server, `memory_search`) | Removed `93274701` (2026-10-21) | Nothing. `js/memory.py` is session JSONL persistence, not recall memory |
| `js/tui.py` | Textual `--tui` REPL | Removed `62405ca3` (2026-09-28) | Nothing. The REPL is `js/repl.py` (`start_repl()`); the model picker became `js/picker.py` (`pick_model()`) |
| `js/activity.py` | Active-request/tool tracker for the `PROGRESS_INTERVAL` heartbeat | Removed `6599be05` (2026-10-21) | Nothing. What `-p` shows of tools: `TOOLS_DISPLAY` setting, `js/tool_display.py`, `js/console.py` |
| `js/tags.yaml` | Topics Jev used to tag sessions | Removed `781491ec` (2026-10-20) | Nothing. The picker shows last lines instead (`js/session_picker.py`) |
| `prompts/` (top level) | Stock agent prompts (`commit`, `defaultagent`, `slim`, `twotool`) | Moved `6baede24` (2026-11-14) | `defaults/agents/<name>/`; loaded by `js/persona.py`. `twotool` later removed |
| `js/prompts/` | Never on main | — | `defaults/agents/` |
| `js/tools/` | Never on main (gitignored as `/js/tools/`) | — | `js/toolkit/` for code, `defaults/tool_descriptions/` for model-facing text |
| `js/defaults.json` | Never on main | — | `defaults/jsrc` (stock values), `js/settings.py` (registry) |
| `js/telemetry.py` | Never on main | — | `js/runtime.py` (`class Telemetry`) |
| `js/render_tools.py` | Never on main | — | `js/tool_display.py` (`render_exchange()`), `js/toolkit/tool_screen.py` (`tool_output()`) |
| `js/invocation.py` | Never on main | — | `js/config.py` (`InvocationSources`), built in `js/cli.py` (`_invocation_sources()`) |
| `js/prompt_client.py` | Never on main | — | `js/prompt_run.py` (`PromptClient`) |
| `js/knobs.py` (named in old plans) | Never shipped | — | `js/turn_settings.py` (`TurnSetting`) |
| `js/toolkit/mcp.py` (named in `docs/mcp-plan.md`) | Never shipped | — | `js/mcp/host.py` and the `js/mcp/` package |

## Tests

| Old path | Fate | Now |
|---|---|---|
| `tests/test_meta_registry_cluster.py` | Renamed with meta.py `305b7161` | `tests/test_subagents_registry_cluster.py` |
| `tests/test_output_guard.py` | Removed `037a3c81` (2026-10-20, tests that pinned taste) | Nothing |
| `tests/test_printonly.py` | Removed with `--printonly` `c4a0ca1d` (2026-11-16) | Nothing |
| `tests/test_codex_oauth.py`, `tests/test_xai_refresh_lock.py` | Removed with the OAuth logins `74d43ddd` | Nothing |

Still present and often opened: `tests/test_thinking_wire.py`,
`test_interactive_tools.py`, `test_stable_prompt_prefix.py`,
`test_result_byte_budgets.py`, `test_output_widths.py`, `test_json_flags.py`,
`test_parallel_tools.py`, `test_steering.py`, `test_prompt_expansion.py`,
`test_extra_flag.py`, `test_kernel_toolbox.py`, `test_lazy_tool_discovery.py`,
`test_tool_runtime_smoke.py`, and the helpers `tests/turn_driver.py`,
`tests/repl_driver.py`.

## Docs and other files

| Old path | Fate |
|---|---|
| `docs/hardcoded-behaviour.md` | Removed `094ad49f` (2026-11-17); the commit says it described code that was gone. Its "seams" audit has no successor. |
| `docs/ARCHITECTURE.md`, `docs/cli-controls-spec.md`, `docs/ledger-10-30.md`, `docs/technical/` | Never on main. Architecture: `AGENTS.md` "Architecture in one breath", then `docs/technical-guide.md` and `docs/tool-system.md`. |
| `docs/ast-search-friction.md` | Removed `ec5626cb` (2026-11-24) with the `ast_search` tool. |
| `docs/wiki.md`, `docs/drain.md`, `docs/artifact.md` | Removed 2026-08-09 with those features. Wiki wrapper: `tools/wiki`, `js/toolkit/wiki/`, `docs/user-guide.md`. |
| `docs/plans/*`, `docs/config.example.toml` | Removed 2026-06 to 2026-08; config is jsrc set-scripts (`defaults/jsrc`). |
| `tools/envctx.c` | Still present: shell/C hybrid that emits compact environment context; prompts run it as `sh "$JS_ROOT/tools/envctx.c"`. |
| `~/.js/agents`, `~/.js/skills` | Still work: links to `etc/agents` and `lib/skills`. |
| `~/.js/sessions`, `~/.js/toolbox`, `~/.js/work`, `~/.js/logs`, `~/.js/state`, `~/.js/config` | The layout before `etc/` and `var/`; js does not start in a home of it. In a home of the current layout one of them that comes back is removed at start when empty and named in a warning when it holds files. Now `var/sessions/<project>/<chat>/`, `bin/`, `home/<agent>/<chat>/`, `var/log/`, `var/lib/`, `etc/`. |
