# docs/: which pages to trust

House rule: when a page in `docs/` disagrees with the code, the code is right.
Nobody rereads `docs/` to keep it current. A page is a good map of an area and
a bad source of exact names. Use a page to learn where to look, then confirm
every path, setting, flag and function name in the code (`rg -n NAME js`).
If you change the area a stale page describes, correct or delete the stale
text in the same change.

Verdicts below come from checking several concrete claims per page against
the code at the commit `c66e9146` (2026-11-29). They will drift. Re-check a claim
before acting on it.

- **TRUSTWORTHY / MOSTLY OK**: structure and mechanics hold; edge details may be off.
- **STALE IN PARTS**: right in general, with specific wrong paths or behaviours (listed).
- **STALE**: the page directs you to do something the repo no longer does.
- **HISTORICAL-DESIGN**: a plan, audit or measurement record. Good for *why*; not a reference for *what is*.

| Page | Covers | Verdict | Known wrong (doc -> code) |
|---|---|---|---|
| `README.md` | Index of the docs | MOSTLY OK | Linked pages carry the caveats below |
| `user-guide.md` | Operator guide: CLI, REPL, media, scaffolding, sessions | STALE IN PARTS | Shows sibling `<session>.jsonl`/`.txt` files -> they are `<chat>/session.jsonl`, `<chat>/session.txt`, children in `<chat>/agents/` (`js/paths.py` docstring). Says only jsrc, agents, skills, commands, tools use project `.js/` -> `tools.yaml` and `JS.md` are read from project `.js/` too |
| `technical-guide.md` | Architecture, module map, prompt loading, dispatch, compaction | STALE IN PARTS | Says the swarm runner runs every member in one process -> by default it shards across runner processes (`js/swarm_run.py`). Says bench conversations are unsaved -> each case, and the setup when there are setup exchanges, is a saved chat (`js/bench.py`) |
| `configuration-and-sessions.md` | Settings layers, home and project layers, journals, rotation | STALE IN PARTS | Says `js acp` -> it is `js --acp`. Generated chat kinds omit `bench`. "No lock files" -> true for chats (`flock`), but `--lock` creates `run.lock` (`js/agent_lock.py`) |
| `models-and-providers.md` | Routing, endpoints, credentials, sampling, aliases, vision | MOSTLY OK | The `fs_search` note omits `TOOL_BINARY_PATH_FALLBACK` (`js/tool_binaries.py`) |
| `tool-system.md` | Tool types, policy, registry, dispatch, read ledger, MCP | MOSTLY OK | `additionalProperties: false` only on synthesized schemas; explicit `input_schema` passes through (`js/toolkit/core.py`) |
| `tools-reference.md` | Every tool's arguments and behaviour | STALE IN PARTS | Toolbox example at `<config dir>/toolbox/` -> `<home>/bin/word_frequencies.py`, seeded only when enabled (`js/toolkit/toolbox.py`) |
| `subagents.md` | `task`, job control, child sessions, isolation | MOSTLY OK | The introduction says calls always return handles; the later section has the full rule (synchronous where results are not delivered back, `background=`). A child of an unsaved (`os.devnull`) parent stays unsaved rather than claiming a `task` chat (`js/toolkit/subagents.py`) |
| `skills-implementation.md` | Skill discovery, loading, filtering | STALE IN PARTS | Later sections say no listing budget -> 8,192-byte budget; the enum is dropped and discovery used when it does not fit (`js/toolkit/skill.py`) |
| `inline-directives.md` | Prompt substitutions, code directives, escaping | STALE IN PARTS | Override at `<home>/secret-patterns` -> `<home>/etc/secret-patterns`. Code directives "always run in the invocation dir" -> `-C` and `--bench` change the directory first |
| `prompt-text.md` | Snippets and overrides | STALE IN PARTS | Override at `<home>/snippets/` -> `<home>/etc/snippets/<name>.md` (`js/snippets.py`) |
| `headless-json.md` | `--json`, `--json-stream`, listings | MOSTLY OK | Bench rows now carry `session`, plus a top-level `setup` row when there are setup exchanges |
| `swarm.md` | Bus tools and files, delivery, sharding | STALE IN PARTS | Member sessions are in one shared `swarm-…` chat directory under `var/sessions/` (its path is in the pointer file `ROOT/.swarm-chat`), not each member's own project |
| `managed-toolkit.md` | Managed binaries, pins, repair | MOSTLY OK | A present but non-executable managed file also falls back to PATH (with `TOOL_BINARY_PATH_FALLBACK` on); Android without Termux uses PATH |
| `testing-and-development.md` | Provisioning, offline/live tests, recipes | MOSTLY OK | Its `--only-shell` browser install does not satisfy the browser tests; use `just install-browser` |
| `generate-media.md` | Media design plus research | HISTORICAL-DESIGN | Proposed `--force`, `--seed`, `--param` do not exist; there is `--param-json` (`js/generate_cli.py`) |
| `mcp-plan.md` | Original MCP proposal | HISTORICAL-DESIGN | Trust only the note at the top: no `mcp` SDK, names are `server__tool`, JSON settings, `js/mcp/host.py` |
| `refactor-plan-settings-and-turn.md` | Settings/turn refactor plan | HISTORICAL-DESIGN | `js/knobs.py` became `js/turn_settings.py`; `ModelCaller` in `js/turn_call.py` |
| `sessions-and-home-design.md` | Home migration, chat storage, picker, jail design | HISTORICAL-DESIGN | Mid-turn checkpoints skip the `.txt` refresh |
| `nonblocking-windows.md` | Async turns, windows design | HISTORICAL-DESIGN | Agent identity on every event and irciipy rendering are roadmap |
| `performance.md`, `swarm-performance.md` | Dated measurements (`performance.md` was `harness-performance.md`, its benchmark since removed) | HISTORICAL-DESIGN | Figures are for that machine and date |
| `compaction-adversarial-audit.md`, `compaction-cache-accounting.md` | Compaction failure audits | HISTORICAL-DESIGN | Pass counts are historical |
| `js-vs-big-three.md` | Comparison with Claude Code, Codex, pi | STALE IN PARTS | Retry budget 10 -> `RETRY_COUNT_MAX` default 3 (`defaults/jsrc`, `js/retry.py`). "Entirely lacking" lists shipped features |
| `ircii/` (`event-system.md`, `ircii_dsl.py`, `ircii_test.irc`) | ircII-programmable loop vision and a standalone interpreter | HISTORICAL-DESIGN | Exit-3 argument rewrite hooks already ship (`js/hookexec.py`). The DSL is not the harness hook engine (`js/events.py`, `js/repl_hook_commands.py`) |
| `agents/issue-tracker.md`, `agents/triage-labels.md` | Issue publishing and triage labels | STALE | Direct agents to GitHub Issues -> issues are **beads** (`bd`), per `AGENTS.md` |
| `agents/domain.md` | Domain glossary/ADR use by skills | STALE IN PARTS | Names `/grill-with-docs` and `/domain-modeling`, which are not stock skills; no `CONTEXT.md` or `docs/adr/` exist |

## Pages agents reach for that do not exist

`docs/ARCHITECTURE.md`, `docs/hardcoded-behaviour.md`, `docs/cli-controls-spec.md`,
`docs/technical/`: see `old-names.md`. For architecture, read `AGENTS.md`
"Architecture in one breath", then `docs/technical-guide.md`.

## Better sources than docs/ for exact facts

| Fact | Source |
|---|---|
| Flags | `js/command_line.py`, or `just run --help-full` |
| Setting names and defaults | `js/settings.py`, `defaults/jsrc`; `/set` in the REPL dumps all |
| Home and chat layout | `js/paths.py` docstring |
| Tool contracts | `defaults/tool_descriptions/<tool>.md` |
| Operator-visible strings | `js/messages.py` |
| Model-visible injected text | `defaults/snippets/<name>.md` |
| Recipes | `just` (lists them), `justfile` |
| House rules | `AGENTS.md` (`CLAUDE.md` is a symlink to it) |
