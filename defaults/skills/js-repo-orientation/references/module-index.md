# js module index: question -> file

Every module under `js/`, `js/toolkit/` and `js/mcp/`, grouped by subsystem,
one line each (the small `js/toolkit/wiki/` package gets one row). `(~N)` is the line count where a file is large
enough that it matters for how you read it. Nearly every module opens with a
docstring that says what it owns; the top 20 lines of a file confirm an entry here.

Two searches find most things faster than this index:

- **An error or notice text you saw on screen**: `rg -n 'the text' js/messages.py`
  gives the constant (`TOOL_ENTRY_UNMATCHED = Message("Tool entry {entry!r} in {where} names no tool; ignored.")`),
  then `rg -n 'TOOL_ENTRY_UNMATCHED\b' js` gives the code that says it
  (`js/toolkit/policy.py`). Nearly every operator-facing string is a named
  `Message` in `js/messages.py`; when the text is not there, `rg` it in `js/`.
- **Text the model was sent that is not a prompt or tool result** (reminders,
  "prompt changed", compaction notes): usually a snippet,
  `defaults/snippets/<name>.md`, rendered by `snippets.render('<name>')`;
  `rg -n "render\(['\"]<name>" js` finds the caller. A few reminders are
  assembled inline; `rg` a phrase of the text in `js/`.

## Entry and command line

| File | What lives there |
|---|---|
| `js/__init__.py` | Package marker. |
| `js/__main__.py` | `python -m js`. |
| `js/entry.py` | The console-script entry (`js.entry:main` in pyproject). A bare `js --help` or `-h` is answered from `command_line` alone; everything else goes to `cli`. |
| `js/cli.py` (~770) | `main`: a command from `commands.py` when argv[0] names one; `--acp` and `--models-edit` intercepted before parsing; else parse, settle the run (`run_assembly`) and dispatch the mode: listing, `--bench`, `--compact`, `--commit`, `-p`, or the REPL (headless when stdin is not a terminal). Also `_invocation_sources()`. |
| `js/command_line.py` | The argparse parser: the flags, their groups (`MODES`, …) and help text. Look here first for "is there a flag for X" (`--models-edit` is handled in `cli.py` before argparse). |
| `js/commands.py` | The `COMMANDS` table: `generate`, `init`, `rotate`, `cleanup`, `schedule`, each module's own `main(argv)` with its own parser. |
| `js/cli_options.py` | Invocation-local prompt and tool overrides shared by the CLI modes. |
| `js/home_cli.py` | Resolves `--home` before anything reads the profile. |
| `js/listings.py` | The `--list-*` printers: `--list-models` as text or JSON; `--list-sessions`, `--list-providers`, `--list-logins` need `--json`. |
| `js/verify.py` | Read-only validation of config, agent prompts and reachable skills. |
| `js/migrate_config.py` | `js --migrate-config`: legacy `config.toml` -> jsrc set-script. |
| `js/dotenv.py` | `.env` loading. |

## Run modes and side commands

| File | What lives there |
|---|---|
| `js/prompt_run.py` (~690) | A `-p` run: one prompt (or the agent's startup exchanges) to an answer, stdout or JSON events, and the Continue line. Holds `PromptClient` for protocol-client input. |
| `js/headless.py` | `--json` final object and `--json-stream` JSON Lines. |
| `js/bench.py` | `js --bench SELECTOR`: the benchmark cases a selector (`AGENT[:NN..MM]`, globs, repeated flags) names, one after another, one row each; each case, and the setup when the agent has setup exchanges, is a saved chat in the run's `bench-…` directory; `--session RUN` finishes an interrupted run. |
| `js/stats.py` | Turn-stat aggregation, JSON/CSV for `--bench` and `--stats-json/--stats-csv`. |
| `js/commit_cli.py` | `js --commit [DIR]`: snapshot the worktree, survey, run the commit agent. |
| `js/commit_helper.py` | `python -m js.commit_helper -C DIR survey\|stage <file> <hunks\|all>\|commit <msgfile>`: the deterministic staging the commit agent drives. |
| `js/acp_agent.py` | ACP v1 stdio entry point (`js --acp`) and session adapter. |
| `js/acp_turn.py` | Runs an ACP prompt through the headless entry point. |
| `js/loop_controller.py` | Repeats whole CLI invocations as fresh processes. |
| `js/agent_lock.py` | Opt-in `--lock`: one `--lock` run per agent at a time (`run.lock`); unlocked runs ignore it. |
| `js/swarm.py` (~750) | The swarm bus: one inbox per agent, a message is a file, the room log is the blackboard. |
| `js/swarm_run.py` (~820) | Swarm members on one loop per runner process (`python -m js.swarm run SPEC.json`), sharded across runners (auto target about 16 agents each, capped by CPUs). |
| `js/generate_cli.py` | `js generate`: media generation command line. |
| `js/generate_files.py` | Media inputs, output naming, atomic publication. |
| `js/generate_http.py` | Submit/retrieve/reconnect (Grok video jobs). |
| `js/generate_request.py` | Encode an operation as the endpoint's HTTP request. |
| `js/generate_route.py` | Media and writer route resolution. |
| `js/generate_space.py` | Gradio Space API calls. |
| `js/generate_writer.py` | One tool-free writer call for media prompts. |
| `js/init_cli.py` | `js init`, `js init --full`, `js init agent NAME` (templates in `defaults/scaffold/`). |
| `js/init_home.py` | `js init` inside a js home: layout dirs, the `agents`/`skills` links, empty `jsrc`. |
| `js/install.py` | The questions `just install` asks: missing keys, default model. |
| `js/rotate.py` / `js/rotate_cli.py` | `js rotate [AGE]`, `--restore`, `--dry-run`: old chats/logs into `var/archive/`. |
| `js/archive.py` | The archive tree mirroring `var/`; live-path vs archive reads. |
| `js/cleanup.py` / `js/cleanup_cli.py` | `js cleanup [DIR ...]`: deterministic workspace rules, then the stock `util/cleanup` agent where needed. |
| `js/schedule_cli.py` | `js schedule`: daily user jobs for rotate/cleanup (`defaults/schedule/`). |
| `js/catalog_refresh.py` | `python -m js.catalog_refresh AGE_MAX`: background models.dev download. |

## Configuration, settings, paths

| File | What lives there |
|---|---|
| `js/settings.py` (~630) | The setting registry: every settable name, type, default layer. "Is X a setting?" starts here. |
| `js/turn_settings.py` | `TurnSetting` rows: the settings a turn reads, projected into `Config` and (with `on_context`) `ToolContext`, inherited by subagents. |
| `js/config.py` (~690) | `Config` (env read once; fields not reassignable, though the REPL builds a live turn config), `InvocationSources`, instruction-file loading (`JS.md`/`AGENTS.md`). |
| `js/setting_layers.py` | The layers over `defaults/jsrc` and `collect_settings`: defaults < home jsrc < chain `.js/jsrc`, `.js/jsrc.local` < presets < env < `--extra`. |
| `js/setting_values.py` | `coerce_value` (text -> typed value, shared by `set`, env, `--extra`) and jsrc spelling. |
| `js/setcmd.py` | The settings verbs (`set`, …) for the command table. |
| `js/jsrc_line.py` | How one jsrc line splits into verb and argument; JSON-literal strings. |
| `js/jsrc_save.py` | `/save`: changed settings and `/fset` entries written into the user jsrc in place (the border layer's jsrc under isolation). |
| `js/jsrc.template` | Template text for a generated jsrc. |
| `js/rename.py` | Old setting names -> new ones (used by `scripts/rename-settings.py`). |
| `js/compaction_settings.py` | The compaction settings with their jsrc defaults. |
| `js/paths.py` (~980) | Every location outside a project: the home layout (its docstring is the map), `project_root`, `project_dirs`, `isolation`, `chat_dir`, `project_namespace`, generated chat names. |
| `js/home.py` | Startup work on the home: sweep `tmp/`, warn about the pre-`etc/var` layout. |
| `js/sampling.py` | Typed sampling settings and where each goes in a request. |
| `js/reasoning.py` | The effort setting, translated per model. |
| `js/paranoid.py` | `PARANOID_MODE`: hide secrets on the operator's screen and keep a tool's process to `SHELL_ENV_KEEP` (`tool_environment`). |
| `js/secret_patterns.py` | The secret-patterns file (`defaults/secret-patterns`, override `<home>/etc/secret-patterns`). |

## Agents, prompts, skills

| File | What lives there |
|---|---|
| `js/persona.py` | Agent prompt directories: `*.md` prompt text + `agent.yaml` (model, reasoning, tools); `load_agent_prompt_spec()`; sets `JS_ROOT`/`JS_HOME`/`JS_WORK` for prompt code. |
| `js/agent_files.py` | Filename conventions shared by agent discovery and loading. |
| `js/agent_messages.py` | Seed a conversation from an agent's user/agent message files. |
| `js/agent_migration.py` | Old manifests (`00-tools.yaml`, frontmatter) -> `agent.yaml` (`just migrate-agents`). |
| `js/model_profiles.py` | Per-model tool surfaces: `agent.yaml` `models:` and `TOOL_PROFILES`. |
| `js/promptexpand.py` | Inline directives in system prompts; single-pass on purpose (the injection guard). |
| `js/snippets.py` | Model-facing text in `defaults/snippets/*.md`, overridable under `<home>/etc/snippets/`. |
| `js/skills.py` (~700) | Skill discovery (layers, whole-directory shadowing), metadata, `disable-model-invocation`. |
| `js/skill_picker.py` | `/skills` picker. |
| `js/prompt_commands.py` | Markdown slash commands: `etc/commands/NAME.md` is `/NAME`. |

## Models, providers, the wire

| File | What lives there |
|---|---|
| `js/model_client.py` (~740) | The model I/O boundary over the Vercel AI Python SDK (`ai`). |
| `js/providers.py` (~740) | Provider registry and runtime resolution (`custom_responses`, `xai`, …). |
| `js/routing.py` | Provider/model route resolution. |
| `js/endpoint_uri.py` | `-u` / `JS_BASE_URL` endpoint parsing. |
| `js/logins.py` (~910) | Multi-provider login state and cached model lists. |
| `js/login_cli.py` (~810) | Terminal login/logout. |
| `js/login_defaults.py` | Server and per-model defaults saved with a login. |
| `js/curses_menu.py` | The login screens' curses widgets. |
| `js/model_metadata.py` (~870) | Capability lookup over the models.dev catalog. |
| `js/model_matching.py` | Routed names -> dated catalog rows. |
| `js/context_window.py` | A model's context window: overrides, server report, models.dev. |
| `js/served_limits.py` | Limits read from what a server reports. |
| `js/request_params.py` | A request's parameters: sampling per wire, budgets, prompt-cache key. |
| `js/stream_transport.py` | The request's HTTP layer and network channel. |
| `js/stream_protocols.py` | Stream readers: reasoning blocks, Anthropic thinking/redacted thinking, `reasoning_content`, Responses. |
| `js/provider_errors.py` | Provider failures named: status, retryable, workaround rejections. |
| `js/retry.py` | The retry budget (`RETRY_COUNT_MAX`, default 3). |
| `js/cache_keepalive.py` | Keep the prompt cache warm while the REPL idles. |
| `js/owning_loop.py` | A coroutine on its own loop, SDK teardown noise filtered. |

## The turn loop

| File | What lives there |
|---|---|
| `js/run_assembly.py` | Config + agent + model -> a settled run, which `-p`, the REPL, `--bench` and swarm agents start from. |
| `js/conversation.py` | A session's history across turns; `-p` and swarm agents run through it. |
| `js/runtime.py` (~830) | The tool-use loop: `run_turn_async`, dispatch, fan-out, `Telemetry`. |
| `js/turn_call.py` | One model call (`ModelCaller`), through what providers do to it. |
| `js/turn_stream.py` | A turn's events and the streamed reply. |
| `js/turn_dispatch.py` | A batch of tool calls: reads in parallel, writes alone, fan-out on the loop, results capped. |
| `js/turn_budget.py` | The conversation a turn sends and the context budget it is held to. |
| `js/turn_surface.py` | The session record of a turn's tool surface. |
| `js/tool_calls.py` | Model tool calls made runnable: aliases, repaired args, batch normalization. |
| `js/tool_args.py` | Model-emitted argument JSON repair. |
| `js/tool_errors.py` | Repeated tool errors counted across a turn. |
| `js/tool_result_messages.py` | A tool result as the provider reads it, as history, as SDK messages (images included). |
| `js/result_caps.py` | Result byte caps: cut, spill, media fit, batch cap. |
| `js/context_budget.py` | Context-window accounting (cache reads/writes). |
| `js/supervisor.py` | One registry of running jobs on one event loop. |
| `js/events.py` | Typed event names and hook registration (ircII-style `on`). |
| `js/output.py` | The one shape every output event takes on its way to a view. |
| `js/hookexec.py` | `/exec CMD` and `exec` hooks (exit 2 refuses, exit 3 rewrites args). |
| `js/standalone_hooks.py` | jsrc `on` handlers kept outside the REPL. |
| `js/debug_trace.py` | The full request trace written to file. |

## Compaction

| File | What lives there |
|---|---|
| `js/compaction.py` | The one "history is too big" decision and the deed; three triggers funnel here. |
| `js/compaction_summary.py` | The summary prompt, hint and summarizer call. |
| `js/compaction_flight.py` | Durable records of every compaction attempt. |
| `js/microcompact.py` | Room without a summary: old tool results cleared in place. |

## Sessions, history, storage

| File | What lives there |
|---|---|
| `js/memory.py` (~1120) | JSONL session persistence, versioned; tolerant loader. (Not "memory" in the recall sense.) |
| `js/history_record.py` | A message's history record and the SDK message it becomes. |
| `js/message_times.py` | Event times carried on records. |
| `js/session_store.py` | Where chats live and how a name finds one. |
| `js/session_catalog.py` | Start records, titles, branches, liveness. |
| `js/session_index.py` | The SQLite catalog/search index under `var/cache/`; `catch_up` before a listing. |
| `js/session_binary.py` | The `js-sessions` binary (`rust/sessions`): its path, running a mode. |
| `js/session_query.py` | The picker's kinds, grammar and order in Python: the reference the binary is tested against. |
| `js/session_picker.py` | `/session` and bare `js --session`: runs the binary's picker; branching at a message. |
| `js/session_text.py` | The readable `session.txt` beside `session.jsonl`, and what the index stores. |
| `rust/sessions/` | The `js-sessions` binary: picker, `--list-sessions`, staleness walk (README = contract). |
| `rust/term/` | The `js-term` binary: ptyd's terminal engine, one session over JSON lines (README = contract). |
| `js/transcript.py` | Visible-screen transcript (`screen.log`). |
| `js/resume_view.py` | A resumed session's last exchanges, redrawn. |
| `js/media.py` | Session media stored once by content. |
| `js/usage.py` | Token and dollar totals per session. |
| `js/held.py` | Held write content (`from_held`) for failed `write` calls. |
| `js/prompt_history.py` | Every line submitted at a REPL prompt. |
| `js/oslock.py` | `flock` locks on existing files/dirs; no lock files. |
| `js/toolstats.py` | One session's tool traffic as JSON. |

## REPL, screen, display

| File | What lives there |
|---|---|
| `js/repl.py` (~1290) | The REPL: startup, input loop while a turn runs, turn queue, steering, `/session` re-exec. |
| `js/repl_state.py` | Live state for one session, the `Command` row, `on` events. |
| `js/repl_commands.py` | The slash-command table, dispatcher, `/help`, `/load`, aliases, jsrc startup run. |
| `js/repl_agent_commands.py` | `/persona`, `/tools`, `/skill`, `/skills`. |
| `js/repl_hook_commands.py` | `/on`, `/exec`. |
| `js/repl_job_commands.py` | `/jobs`, `/cancel`, `/flush`. |
| `js/repl_model_commands.py` | `/model`, `/pick-model`, `/provider`, `/baseurl`, `/apikey`, `/login`, `/logout`, `/models`, `/refresh-model-catalog`. |
| `js/repl_session_commands.py` | `/reset`, `/wipe`, `/turns`, `/cost`, `/copy`, `/view`, `/session`, `/name`, `/compact`, `/quit`. |
| `js/repl_settings_commands.py` | `/set`, `/fset`, `/show`, `/save`, `/compact-auto`. |
| `js/repl_window_commands.py` | `/window` (ircII window ops). |
| `js/repl_workspace_commands.py` | `/cd`, `/add`, `/drop`. |
| `js/replcomplete.py` | Tab completion. |
| `js/screen.py` (~860) | Three-region screen: scrollback, status bar, input line. |
| `js/screen_scrollback.py` | Scrollback text, in-place redraw, folding reasoning. |
| `js/status_bar.py` | The status bar line and its tick. |
| `js/subagent_windows.py` | Subagent windows. |
| `js/picker.py` | prompt_toolkit model picker (`pick_model()`). |
| `js/keys.py` | Named key actions and the keybindings file. |
| `js/exline.py` | The `:` ex line of the vi buffer. |
| `js/pastes.py` / `js/clipimage.py` / `js/attach.py` | Paste markers, clipboard images, attached files. |
| `js/motd.py` | Startup art. |
| `js/fset.py` | `/fset`: how everything looks (`defaults/fset`, `defaults/themes/`). |
| `js/console.py` | The console sink drawing output events. |
| `js/display.py` | Model text to a screen: Markdown, the answer stream. |
| `js/reasoning_display.py` | Reasoning presentation. |
| `js/tool_display.py` | Tool exchanges as drawn (`render_exchange()`). |
| `js/kernel_display.py` / `js/network_display.py` / `js/usage_display.py` | Kernel, network and usage rendering. |
| `js/text_layout.py` / `js/text_bytes.py` / `js/control_sequences.py` | Cell widths and wrapping; UTF-8 byte budgets; control sequences neutralized. |
| `js/messages.py` (~2210) | Every operator-facing string, by name. |

## Process, jail, binaries, MCP config

| File | What lives there |
|---|---|
| `js/capped_process.py` | Subprocesses with capped retained output, pipes drained. |
| `js/jail.py` (~1020) | `js -C DIR`: the bubblewrap jail. |
| `js/tool_binaries.py` / `js/tool_releases.json` | Pinned, checksummed binaries in `tools/bin` (rg, fd, bat, fzf, obscura, aria2c); `python -m js.tool_binaries`. |
| `js/tooldiag.py` | Byte cost per tool (`just tool-bytes`). |
| `js/imagefit.py` | Images fitted before sending. |
| `js/mcp_config.py` | MCP config parsing without importing a client. |

## js/toolkit/ (the tools)

Model-facing contracts are `defaults/tool_descriptions/<tool>.md`, not code.

| File | What lives there |
|---|---|
| `__init__.py` | Names the shared core; `STOCK_CONTEXT`. |
| `core.py` | `Tool`, `ToolContext`, `call_tool()`, schema synthesis. |
| `registry.py` | Registry assembly and per-agent selection: `stock_registry()`, `.resolve()`, `.select()`, `.openai_specs()`. |
| `policy.py` | the one tool-entry grammar (`NAME[:modifier]`, `parse_text`) and `tools.yaml`; "matched no tool" notices. |
| `descriptions.py` | Markdown descriptions with conditional sections. |
| `discovery.py` | `tool_discovery`: lazy per-turn tool loading. |
| `tool_suites.py` | Compatibility suites (pi) registration. |
| `presentation.py` / `tool_screen.py` | How each tool is drawn. |
| `results.py` | Result adapters, spill and cut. |
| `sanitize.py` | Parameter coercion helpers. |
| `fs.py` (~1000) | File tools with read-before-write rails. |
| `fs_tools.py` | The fs suite wiring and the path-skill offer. |
| `file_bytes.py` / `reads.py` | File bytes and hashes; the read ledger. |
| `file_search.py` | `fs_search` over ripgrep. |
| `path_hints.py` | Hints for missing paths. |
| `patch.py` | `patch`: exact replacement with fuzzy quote/dash/space match. |
| `undo.py` | Undo snapshots. |
| `notebook.py` | the cell view `read` gives an `.ipynb`. |
| `shell.py` | `shell` and background handles, `live_tail()`. |
| `terminal.py` | `terminal_session` / `terminal_snapshot`: client of the `js-term` engine (`rust/term`). |
| `fetch.py` | `fetch` (http/https/file, `save=`). |
| `web_search.py` | `exa_search`, `tavily_search`, `serper_search`, `grok_search`, `docs_search`, `browse`. |
| `browser.py` | `browser_probe` (Playwright). |
| `python_kernel.py` / `python_kernel_bridge.py` / `python_kernel_client.py` | `kernel` tool, and `tools.<name>()` inside cells. |
| `toolbox.py` | `toolbox` (saved tools in `<home>/bin`, `.js/bin`); `toolbox_examples/word_frequencies.py`. |
| `jev.py` | `jev` (TypeSafe). |
| `skill.py` | `skill` tool; 8,192-byte catalog budget. |
| `subagents.py` | `task`; `callable_agent` limits it to the agents under `subagents/`. |
| `generate.py` | `generate`: `js generate`'s pipeline as a tool. |
| `subagent_gate.py` | `SUBAGENT_WORKERS_MAX` gate across loops. |
| `task_jobs.py` | Task handles: poll, wait, kill, send. |
| `bus_tools.py` | Swarm bus tools (`send`, `who`, `claim`, …). |
| `pi_bash.py` / `pi_files.py` | pi-compatible `pi_bash`, `pi_read/edit/write`. |
| `wiki/` | `wiki_convert`, `wiki_write`, ingest close-out for wiki agents. |

## js/mcp/

| File | What lives there |
|---|---|
| `__init__.py` / `types.py` | MCP primitives and typed wire models. |
| `protocol.py` | JSON-RPC 2.0 peer. |
| `client.py` | Client features and recovery (in-tree, no `mcp` SDK). |
| `transports.py` | stdio/HTTP transports. |
| `host.py` | Lazy MCP host for a turn; tools named `server__tool`. |
| `redaction.py` | Scrub credentials from server data. |
