# Technical Guide

This is the architecture guide for contributors and agents working on `js`.

## Package Entry Points

`pyproject.toml` exposes:

```toml
[project.scripts]
js = "js.entry:main"
```

`js/__main__.py` delegates to the same CLI path.

## Runtime Shape

One normal prompt run follows this path:

1. `js.cli.main()` parses flags and hands a `-p` run to `js.prompt_run.run()`.
2. `js.run_opening.open_run()` opens the run, as every mode does: it builds
   `Config`, settles the agent and model, holds the chat and reads its history.
3. `js.persona.load_prompt_spec()` loads the selected agent from repo
   `defaults/etc/agents/`, global `~/.js/etc/agents/`, and project `.js/etc/agents/`.
4. `ToolRegistry.select()` filters the default registry by prompt selectors.
5. Existing session messages are loaded through `js.memory.load_replay_messages()`,
   which keeps every assistant's reasoning for replay.
6. `js.conversation.Conversation.turn()` appends the new user message, which
   `-p` writes to the session file before the model is called.
7. `js.runtime.run_turn_async()` loops over model calls and tool calls.
8. The turn is saved after each batch of tool results and when it ends.

The REPL uses the same runtime but keeps the message list in process and
persists each completed turn.

## Module Responsibilities

| Module | Responsibility |
| --- | --- |
| `js/cli.py` | `main`: a command when the first argument names one, else the run's setup, the mode picker, reading stdin into the prompt, `--compact` and `--commit` dispatch |
| `js/commands.py` | the commands (`COMMANDS`): `generate`, `init`, `rotate`, `cleanup`, `schedule`, `expand`, `demo`, `completions`, each a first argument naming the module whose `main(argv)` takes the rest, with its own parser and `--help`; the list `js --help` shows |
| `js/prompt_run.py` | the `-p` run (`run`): its steps from the prompt to the printed answer, its `on` handlers, its stats, the Continue line |
| `js/command_line.py` | the argument parser, and argv read the way it reads it |
| `js/cli_options.py` | invocation-local prompt and tool overrides the modes share |
| `js/bench.py` | `js --bench SELECTOR...`: the benchmark cases a selector names, one after another, one row per case; a run's directory of chats and its resume |
| `js/commit_cli.py` | `js --commit`: snapshot the worktree to `refs/js/snapshots/`, then run the commit agent over it |
| `js/agents_cli.py` | `js agents`: the agent catalog as a table or JSON; `show NAME`: one agent; `new [flags \| -j JSON] NAME`: an agent in the home, from `defaults/etc/scaffold/` |
| `js/init_cli.py` | `js init [--full]`, `js init agent NAME` (`js.agents_cli`): a project `.js/` skeleton, a README/LICENSE/.gitignore, from `defaults/etc/scaffold/`, never overwriting; in the home, `js.init_home` |
| `js/init_home.py` | `js init [-b\|-a]` in the home: the layout directories, a settings.json holding its comment and an empty jsrc, no stock files; `-b` is a rename, `-a` adds `tar czvf` and asks before removing the moved home |
| `js/rotate.py`, `js/rotate_cli.py` | old chats, each its whole directory, and old logs into `~/.js/var/archive` and back (`js.archive` compresses one file per original); `js rotate [AGE]`, `js rotate --restore [SESSION]`, each with `--dry-run` |
| `js/listings.py` | the `--list-*` printers, as text or JSON |
| `js/shell_completion.py` | `js completions SHELL`: the bash, zsh and fish completion scripts, made by walking every command's argparse parser |
| `js/complete_values.py` | the values those scripts ask for at Tab (agents, models, logins, sessions, presets): stdlib only, nothing else of js imported, under 20 ms |
| `js/run_assembly.py` | config, agent and model settled into a run (`settle`), the turn `-p`, the REPL, `--bench` and swarm agents start from; the command that reopens its chat (`resume_command`), the Continue line of `-p` and the Resume line of the REPL |
| `js/run_opening.py` | `open_run`: how `-p`, the REPL, `--compact` and `--bench` each open a run on a session, with what to tell the owner and the model as data |
| `js/routing.py` | the provider and model route a run resolves to, and its credentials |
| `js/conversation.py` | a session's history across turns (`Conversation.turn`), as `-p` and swarm agents run them |
| `js/history_record.py` | the history record of a message, and the SDK message it becomes |
| `js/jailed_git.py` | git as js runs it itself, in a jail of its own (`run`), since a repository's files can name commands for git to run |
| `js/swarm.py` | the swarm bus: inboxes, the room log, claims, the work board, the bus tools |
| `js/swarm_run.py` | every agent of a swarm in one process (`python -m js.swarm run SPEC.json`) |
| `js/board.py` | the agent board: every agent's seat on the bus, what workers post and ask, `js board` and `js say` (`board_cli.py`) |
| `js/board_watch.py`, `js/board_shim.c`, `js/board_hook.py` | what js posts for a worker: files changed outside its folder, commits and pushes |
| `js/observer.py` | the observer: a finished worker's own request continued with an audit prompt, its flag posted to the worker's board |
| `js/repl.py` | the interactive REPL: startup (`start_repl`), the input loop, the turn queue and steering, the status bar, the `/session` switch |
| `js/repl_commands.py` | the REPL's slash commands: the command table (`COMMANDS`), dispatch, `/help`, `/load`, aliases and the startup run of the config files |
| `js/repl_agent_commands.py` | `/tools`, `/skill`: the tools and skills a turn carries |
| `js/repl_hook_commands.py` | `/on` and `/exec`: a command run on an event, and the shell command whose stdout is queued for the next user message |
| `js/repl_job_commands.py` | `/jobs`, `/cancel`: the supervisor's jobs and the queued prompts; `/agents`: the subagent tree |
| `js/agents_view.py` | The agents pane: the subagent tree as rows, its keys |
| `js/toolkit/task_tree.py` | The subagent tree as the `task` tool's text: live state, tokens, kill reports |
| `js/repl_window_commands.py` | `/window`: ircII's op chain over `screen.Windows` and the subagent windows; `/agent`, a window's agent and the system prompt; `/demo`, the demo's window |
| `js/demo.py`, `js/demo_cli.py` | the demo: one of everything js draws, through the console sink, the screen's surfaces and `screen.snapshot`, into a scrollback; its walks (every message, stock tool, colour, display setting and console event) recorded in `Stage.drawn`; the `/demo` window (`DemoWindow`), redrawn by a changed setting (`apply_settings_result`); `js demo`, the same printed |
| `js/repl_model_commands.py` | `/model`: the picker, a switch by name, `list` and `refresh`; the model stamp a turn would write (`live_stamp`) |
| `js/repl_session_commands.py` | `/new`, `/stats`, `/copy`, `/view`, `/session`, `/name`, `/rewind`, `/compact`, `/quit`: the session file and the conversation in it |
| `js/repl_settings_commands.py` | `/set`, `/fset`, `/save`: the effective `/set` view, what `/save` compares against (`mark_saved`), and live state following a changed setting (`apply_settings_result`) |
| `js/repl_workspace_commands.py` | `/cd`, `/jail add`, `/jail drop`: where the session works, and a resumed session put back there (`restore_workspace`) |
| `js/repl_state.py` | the REPL's live state (`ReplState`), its assembly, and carrying live settings into the route and tool registry |
| `js/config.py` | environment parsing, session reservation, model/provider caps, vision heuristic |
| `js/settings.py` | the setting registry (`REGISTRY`, `SettingSpec`), the defaults/settings.json layer (`default_value`, `knob`) and its layout of tabs and sections (`SettingSpec.tab`, `.section`, `.doc`, `in_layout_order`), the live settings store (`live_value`), the operator's store display settings are drawn from (`display_value`) and how a `/set` reaches running agents (`reach`) |
| `js/setting_values.py` | what a setting's value can be: text checked and read into a value (`coerce_value`), and a value spelled as a jsrc line holds it (`config_value_text`) |
| `js/jsrc_line.py` | how one jsrc line reads: its words and verb (`first_word`, `split_command`) and a string value spelled on it (`line_literal`, `from_line_literal`) |
| `js/setting_layers.py` | the config layers over defaults/settings.json (settings files, jsrc files, env vars, `--extra`) and their collection (`collect_settings`) |
| `js/settings_file.py` | a settings.json: read whole and checked as `set` checks each value, one line for a file js cannot use (`read`, `SettingsFileError`); edited in place, a new setting in its stock tab and section with its help (`update`) |
| `js/settings_watch.py` | the REPL re-reading its settings files when one changes: what changed since the last good read (`SettingsWatch.check`) |
| `js/settings_save.py` | `/save`: the changed settings and /fset entries written into the layer's settings.json, `on` and `alias` lines into its jsrc (`save_settings`) |
| `js/turn_settings.py` | the settings a turn reads: one row each, projected from the settings store onto `Config` and `ToolContext` |
| `js/model_client.py` | the model I/O boundary: one streamed call over the Vercel AI Python SDK (`stream_model_async`), its client and wire protocol |
| `js/provider_errors.py` | a provider's failures, named: the status and words each carries, what js does about it (`judge`), `FirstByteTimeoutError`, `StreamIdleError` |
| `js/failures.py` | retry, next model or stop, by the server's words (`decide`); which subscription login a model runs on (`subscription`) |
| `js/stream_protocols.py` | the wire protocols a stream is read through: Anthropic thinking and redacted thinking, Responses |
| `js/chat_completions.py` | chat completions, spoken by js itself over httpx2, `reasoning_content` included |
| `js/request_params.py` | a request's parameters: sampling per wire, output and reasoning budgets, the prompt-cache key |
| `js/stream_transport.py` | the request's HTTP layer: response ownership, the network channel (`NetCall`), the first-byte wait |
| `js/network_display.py` | the network channel's notices and failures, and its installed sink (`install_sink`) |
| `js/owning_loop.py` | an event loop of a sync caller's own: for several coroutines (`owned_loop`, a `-p` run) or for one (`run_owning_loop`) |
| `js/debug_trace.py` | `--debug-file`: the open file (`DebugTraceSink`), the request trace written to it (`emit_request_trace`), and its copy of the tool calls' rows on stderr (`StderrTee`) |
| `js/runtime.py` | the turn loop (`run_turn_async`), recording replies and tool results |
| `js/turn_dispatch.py` | a turn's tool batch run: reads beside reads, writes alone, fan-out on the loop, cancellation (`dispatch_batch`) |
| `js/tool_calls.py` | the tool calls a model made, made fit to run and to record: aliases, argument repair (`tool_args.repair_jsonish`), the assistant message |
| `js/tool_errors.py` | the same error from the same tool counted across a turn (`ToolErrorTracker`) |
| `js/result_caps.py` | a tool result held to its byte caps (`cap_result`, `cap_batch_results`) |
| `js/tool_result_messages.py` | a tool result as the model gets it: provider text, history record, SDK messages with media |
| `js/context_window.py` | a model's context window (`resolve_context_window`), its overrides, and token estimates |
| `js/console.py` | js's console sink (`ConsoleSink`): draws output events on stdout or the screen, folds tool runs (`ToolTrace`); `trace_call`, `trace_result`, `emit_event` |
| `js/turn_stream.py` | a turn's events (`TurnEvents`) and its streamed reply as output events (`StreamSink`) |
| `js/output.py` | output events (`OutputEvent`), the `Sink` a turn emits them to (`Telemetry.sink`), the list of the loop's events and their fields |
| `js/display.py` | answer text on its way to the terminal: the speakers' marks, the answer stream (`Display`) |
| `js/rich_text.py` | Markdown as rows of coloured pieces (`render_markdown`); loads the Markdown parser |
| `js/pieces.py` | the rows of pieces Markdown and tool exchanges are drawn as, wrapped and painted, and their colours (`Theme`) |
| `js/code_colours.py` | code in the colours of a Pygments style; a lexer's rules matched as one regex a state |
| `js/tool_display.py` | a tool exchange as the screen draws it (`render_exchange`), and a run of them as one row (`render_run`) |
| `js/resume_view.py` | a resumed session's last exchanges, in the order a turn drew them (`resume_parts`) |
| `js/text_layout.py` | text in terminal columns: `cells`, `cut_points`, wrapping, the terminal's width |
| `js/control_sequences.py` | model and tool text kept from acting as terminal control sequences (`StreamCleaner`, `clean`) |
| `js/turn_surface.py` | the session file's record of the lazy tool surface, restored per agent in any directory |
| `js/turn_budget.py` | the turn's SDK conversation (`TurnConvo`) and the context budget it is held to (`TurnBudget`) |
| `js/turn_call.py` | one model call with its retries, overflow recovery, escalated resend and signed-reasoning resend (`ModelCaller`) |
| `js/memory.py` | locked JSONL persistence and loader control marks |
| `js/session_text.py` | a session's parse (`_Transcript`), which every lookup of a mark, title or stamp reads: the `session.txt` beside it, and what the index stores for it (summary with its preview and `--list-sessions` fields, message rows, search lines) |
| `js/session_index.py` | the index `var/cache/sessions.sqlite`: `store` keeps a chat's entry; `catch_up` brings it in step for a listing; rebuilt when damaged or of another layout |
| `js/session_binary.py` | the `js-sessions` binary (`rust/sessions`): where it is, running a mode |
| `js/session_plain.py` | the same modes in Python, started where that binary is not there |
| `js/session_cli.py` | `js session`: the chats a query lists, as a table or JSON; `show`, `rename`, and `search`, the picker |
| `js/session_picker.py` | `js session search`, `/session` and bare `js --session`: the binary on the terminal (handed over by the REPL's prompt_toolkit), its choice turned into the session js continues in, a branch made |
| `js/message_times.py` | when each message happened, noted as it happens and taken when its record is written |
| `js/compaction.py` | the "history is too big" decision and the summary that replaces it (`compact_now`) |
| `js/compaction_settings.py` | the compaction settings a run reads, each with its stock default when unset or out of range |
| `js/allocator.py` | has the C library give back what js frees: one arena, large strings mapped, free pages returned when a turn ends, a chat is compacted or a subagent finishes |
| `js/microcompact.py` | old tool results cleared in place, for overflow recovery (`recover_overflow`) or a turn's budget (`clear_for_budget`) |
| `js/compaction_summary.py` | the summary request: the last request replayed with the instructions appended (`replay_messages`), else the conversation as a plain-text transcript; the prompt, the call |
| `js/compaction_attempt.py` | one compaction attempt (`attempt`): its notices (`notice`) and its record in the chat's `session.jsonl` |
| `js/usage.py` | per-session token and cost totals, the `usage` records, the meter a turn charges its calls to |
| `js/run_cap.py` | `--cap`: the run's time and token budget, what each call spends of it, what the agent reads of it, the stop it takes at zero, exit 124; the run's `--leg` |
| `js/prompt_limit.py` | `--leg`: each request counted before it goes out, and refused as one too long for the model when it can be over the limit |
| `js/session_summary.py` | the run's summary from the chat's records, subagents' included: the box `/stats` and the REPL's exit print, the `-:-` lines of `js -p --debug` |
| `js/headless.py` | `js -p --json-stream`: typed runtime events as JSON Lines (docs/headless-json.md); `json_run` wraps a run so stdout ends with its result |
| `js/messages.py` | every string the operator reads, as named entries; the banner slot; each entry's default format |
| `js/persona.py` | prompt-directory concatenation and `agent.yaml` |
| `js/agent_catalog.py` | the agent catalog: each agent's description, kind, layer and health, for `--list-agents`, `--verify` and the task tool's list |
| `js/events.py` | event names, `on` handler table, handler refusals, the approval a program passes to `run_turn_async` |
| `js/hookexec.py` | `exec`: runs a command for the command layer; event JSON on stdin, exit 2 refuses |
| `js/prompt_commands.py` | `~/.js/etc/commands/NAME.md` as `/NAME`, argument placeholders |
| `js/pastes.py` | the input line's parts: a large paste or a clipboard image is one character in the buffer, drawn as `[paste #N ...]` or `[image #N]` |
| `js/mouse.py` | the mouse in the REPL: the wheel, selecting text, the middle button, and giving the terminal its mouse back |
| `js/copy_rows.py` | the marks a renderer puts where it draws a margin, a frame or a line break, and the text a copy takes of such rows |
| `js/clipboard.py` | the clipboard `/copy` and a mouse selection go to |
| `js/toolkit/core.py` | `Tool`, `ToolContext`, argument coercion, handler invocation |
| `js/toolkit/registry.py` | default registry assembly, per-agent surfaces, lazy catalog |
| `js/toolkit/policy.py` | the one tool-entry grammar (agent.yaml, `--tools`, `js init agent -t`, `/tools session`), `tools.yaml` tags and argument bans, `/tools` table |
| `js/toolkit/fs_tools.py` | the fs suite's tool table, and the path-skill offer on read, write and edit results |
| `js/toolkit/fs.py` | read, write, edit and remove tools: files opened as the jail allows, checked against what the model has seen, saved; the unified diff |
| `js/toolkit/pi_text.py` | the `js-files` library (`rust/files`): Pi's rules for the text of the file tools |
| `js/toolkit/pi_plain.py` | the same rules in Python, where that library is not there |
| `js/toolkit/file_bytes.py` | opening and reading regular files, and their hash |
| `js/toolkit/file_search.py` | fs_search (ripgrep), its child processes, and stopping them on cancel |
| `js/toolkit/path_hints.py` | the hint for a path that does not exist: nearest directory, close names, same-tail paths |
| `js/toolkit/shell.py` | shell tool: commands, their background jobs and the output it reports |
| `js/toolkit/fetch.py` | fetch tool: http, https and file:// requests, read inline or saved with `save=` |
| `js/toolkit/skill.py` | skill tool |
| `js/toolkit/subagents.py` | the task tool; `callable_agent` holds a task call to the agents under `subagents/` |
| `js/toolkit/results.py` | tool results: the adapters output sinks share, and the spill and cut that bound what a model gets |
| `js/toolkit/outcome.py` | how a call came out (ok, an answer of no, an error), the rule for every tool, read by the row, the fold, `--json-stream` and toolstats |
| `js/toolkit/presentation.py` | how the screen shows a tool (`Presentation`), and its result parsed for drawing |
| `js/toolkit/reads.py` | the read ledger: what each file held when the model last saw it, so one changed since is not overwritten unseen |

## Rust

`rust/` is a Cargo workspace (`rust/Cargo.toml`, `Cargo.lock` committed) of the
parts js uses: two programs and a library. `just rust-build` (part of
`just install`, `just release` and a wheel's build) puts each in `tools/bin`
beside the other tools under a name that ends in a hash over what the crates
are built from (`js-term-1f0c…`; not the READMEs), and writes that hash to
`js/rust-build`. `tool_binaries.built(NAME)` finds the part of js's own hash as
`resolve_binary` finds any tool, so releases that share the folder each use
their own; `just install` removes the ones no release or checkout names. Where
a part is not built js does the same in Python (`pi_plain.py`,
`session_plain.py`, `terminal_plain.py`). One source is got once
per machine: the five used last stay in `~/.cache/js/rust/` as well, for every
checkout.

`scripts/rust-build.sh` takes the parts of this source that are kept; else it
downloads them; else it compiles them; and without cargo it says in one line
that js goes on in Python. The downloads are files of one GitHub release,
`rust-parts`, which is a prerelease and no version of js.
`.github/workflows/rust-parts.yml` compiles them when a push to main changes
`rust/`, for x86_64 and aarch64 with glibc 2.28 or newer (Debian 10, RHEL 8),
and keeps those of the last five sources. A file's name is the hash and the
machine (`1f0c…-aarch64.tar.gz`), so a changed `rust/` finds none and is
compiled. A download is taken when its checksums are right and its programs run
here. A musl system compiles.

`just rust-test` and `just rust-lint` check them, and the test suite
gets them the same way (`tests/conftest.py`). A program's README is its contract
with js: arguments in, JSON or a JSON line out on stdout, `NAME: why` on stderr
and exit 2 on failure.

`rust/files` is the `js-files` library: what Pi's `read`, `write` and `edit` do
with paths and text, as a copy of Pi 1.11.0's rules in its words
(`LICENSE-PI`). `js/toolkit/pi_text.py` calls it through ctypes, loaded by the
first file call. It opens nothing but a descriptor js hands it. Where it is not
built or does not load, `js/toolkit/pi_plain.py` gives the same answers in
Python; a change to one goes into both, and `tests/test_file_tools.py` runs
against each and compares them.

`rust/term` is `js-term`, the terminal engine behind `terminal_session` and
`terminal_snapshot` (`js/toolkit/terminal.py`). It is ptyd
(github.com/jstamagal/ptyd, the engine's source of truth; `rust/Cargo.lock`
pins the commit) built without its MCP server: a program on a PTY, Ghostty's
VT core (libghostty-vt, built with the Zig 0.15.2 `scripts/ghostty-zig.sh`
provides), kernel-judged settle waits and a PNG renderer. js starts one per
session and speaks JSON lines to it (`rust/term/README.md`); under `-C` the
argv it hands the engine is already the jail's. Where it is not built js starts
`python -m js.toolkit.terminal_plain`, which speaks the same lines with pyte as
the screen, without the mouse, the kitty keyboard, the recording and the
picture; the terminal tests run against both.

`rust/sessions` is the `js-sessions` binary: the session picker and catalog. Python still owns the session files and their parse;
`js/session_text.py` stores each session's summary, message rows and search
text in `var/cache/sessions.sqlite` once the chat has grown by an eighth and
when the REPL ends, and the binary reads that index and never writes it:

- `js-sessions stale` walks the sessions (live and rotated) and names the
  files the index is behind on; `session_index.catch_up` parses those.
- `js-sessions list` is `js --list-sessions --json`; `js-sessions query` is what
  `js session WORD...` keeps.
- `js-sessions pick` is the picker; `js/session_picker.py` runs it on the
  terminal with the home, the directory, the query, the `SESSION_*` settings
  and the theme, and reads back resume, branch or cancel.
- `js-sessions query` prints what the picker would list for a query, for
  tests.

The index layout is `session_index._SCHEMA`; the binary checks it
(`index::SCHEMA`) and refuses another. Both sides change together.

Where the binary is not built, js starts `python -m js.session_plain` in its
place, with the same arguments and answers; `tests/test_session_query.py` and
`tests/test_session_picker.py` run against both.

## Prompt Loading

An agent directory's `.md` files are named by the last word of the stem:
`NN-prompt.md`, `NN-env.md`, `NN-benchmark.md`, `NN-user.md`, `NN-agent.md`.
Only those load; any other `.md` (README, CHANGELOG, notes) is not read. The
system prompt is the `*-prompt.md` and `*-env.md` files, sorted by filename and
concatenated with blank lines. `--system-prompt TEXT` stands in for the
`*-prompt.md` files and keeps everything else about the agent; `--no-env`,
`--you-are`, `--chat` and `--system-prompt-file` leave out the `*-env.md`
files. The manifest is `agent.yaml` in the same
directory:

```yaml
description: Researches a question on the web and in code; returns sourced findings.
kind: subagent
model: cpa/claude-fable-5-1
reasoning: high
tools:
  - read:eager
  - fs_search:eager
  - "terminal_*:lazy"
  - task:eager
```

`tools` entries are `NAME` or `NAME:modifier` (`eager`, `lazy`, `ban`; bare is `eager`) or `tag:NAME`;
resolution and `tools.yaml` are described in [tool-system.md](tool-system.md).
No entries means no tools exposed to the model. A `00-tools.yaml` or a
frontmatter `00*.md` fails the load with a line naming `agent.yaml`.

`snippets` is a list of files of `etc/snippets/`, named without `.md`, whose text
follows the prompt files in the order given; `read_only: true` takes from the
agent every tool, and every call of a tool, that writes anything
([subagents.md](subagents.md)).

`description` is one line on what the agent is for; line breaks in it become
spaces. `kind` is what its prompt is written for: `subagent` (another agent
delegates to it and reads its reply), `chat` (it talks with the operator),
`benchmark` (its `*benchmark.md` turns run with `--bench`) or `stage` (one step
of a pipeline js or a script runs, such as the `js generate` writers). Another
value fails the load. Neither key changes how the agent runs: `--list-agents`
shows them, and the task tool lists each agent under `subagents/` with its
description. What may call an agent is its directory, not its kind:
`subagents/` for the task tool, `media/` for `js generate` and the
`generate` tool, `util/` for the js commands that name it (docs/subagents.md).

### The agent catalog

`js/agent_catalog.py` lists every agent of the layers with the directory a run
of it loads, its layer (`stock`, `home`, `project`) and the lower directories it
shadows. A top-level directory with no agent file of its own that holds nested
agents is a namespace (`benchmarks` for `benchmarks/web-art`), not an agent:
the listing, the tool registry and `-a` all skip it. An agent with no `kind` and
benchmark files is a benchmark by its files.

Each entry's problems name the check that failed: `empty` (an empty directory),
`no-prompt` (no `*prompt.md` holds text; the `.md` files js does not read are
named), `link` (a symlink to nothing), `unreadable`, `load` (the files or
`agent.yaml` do not load, as a run would fail), `kind` (`kind: benchmark` with
no benchmark), `model` (the pinned model routes to a provider with no login, or
to one whose cached model list lacks it), `tool` (an entry selects no tool, or
names an unknown tag). The model check reads the saved logins and the
cached model lists, not the network: a provider with no cached list is a note.
`js --verify` reports the same problems.

### Message files

`N-user.md` and `N-agent.md` initialize a new conversation, ordered by the
numeric `N` (any width; `-` or `_` separators). Matching numbers form an
exchange: the user file is recorded as a user message, then the agent file as
an assistant message, without calling the model. A user file without a matching
agent file runs a normal model turn; it shows only with `--debug`. An agent file
without a user file records an assistant message on its own. Bare `user.md`
and `agent.md` are exchange 0. Two files defining the same numeric role are an
error.

#### The prompt in a user file

`%%PROMPT%%` in a user file is the run's `-p` text; `-p -` reads it from
stdin. A user file that names it in its prose, or in inline code whose output
holds the text, carries the prompt when it is sent, and the last exchange's
answer is the run's answer. Otherwise the prompt is a turn of its own after
the exchanges, as it is for a run that attaches files (`-f`), because the
attachments ride on it.
`\%%PROMPT%%` and `` `%%PROMPT%%` `` stay literal and do not take the prompt.
The value is substituted into inline code bodies too, unquoted: a script that
must not see raw prompt text reads it from `%%CURRENT_SESSION_FULLPATH%%`.

```
cat seed | js -a maker -p -
01-user.md   Write one character from this seed: %%PROMPT%%
02-user.md   !{sh python3 extract.py '%%CURRENT_SESSION_FULLPATH%%'}
             %%PASS%%
```

#### Control words

A user file is expanded when it is reached, so its inline code reads what the
turns before it left: the saved session at `%%CURRENT_SESSION_FULLPATH%%`,
files the model wrote. When the last line of the expanded text is a control
word, the file is a control step: nothing of it is sent, and its agent file is
not recorded. The word is written in the file or printed by its inline code.
A word that ends the prompt is the operator's text, not a control word, in a
file that names `%%PROMPT%%` and does not have that word written in it.

| Word | Effect |
|---|---|
| `%%PASS%%` | go on to the next exchange |
| `%%LOOP%%` | end the run and start the same command line again as a fresh process and session |
| `%%HALT%%` | end the run, and the loop it is in |

A run that ends on `%%LOOP%%` or `%%HALT%%` does not send its `-p` prompt.
Each repeat reads what the first run read from stdin and starts a new session,
independent of `--session`, `--session-key`, `--last`, and `JS_SESSION`.
With `-lp`, the repeat keeps the prompt and starts a new session.
A loop started by `%%LOOP%%` keeps the originating run's `--lock` for its duration
and goes on for as long as each run ends on `%%LOOP%%`;
`--loop N` and `--loop NM` cap it. In the REPL, `--bench` setup and subagents,
`%%LOOP%%` and `%%HALT%%` end the remaining exchanges and nothing else. In an
ACP turn either word ends the turn, which succeeds; nothing repeats. A run
the loop started exits 75 on `%%LOOP%%` and 76 on `%%HALT%%`. A run that ends
on `%%HALT%%` succeeds, and with `--json` or `--json-stream` reports a
successful result. The result of a run repeated by `%%LOOP%%` is that of its
last repeat (see [headless-json.md](headless-json.md)).

```
01-user.md   !{sh cat /tmp/prompt}
02-user.md   !{sh check-done && echo '%%HALT%%' || echo '%%PASS%%'}
03-user.md   !{sh write-next-prompt '%%CURRENT_SESSION_FULLPATH%%' > /tmp/prompt}
             %%LOOP%%
```

A fresh session of an agent with message files never opens the REPL. With no
`-p` the exchanges are the whole run: the last one's answer is printed as a
`-p` answer is, and js exits. With `-p` the run sends the prompt after the
last exchange unless an exchange took it or a control word ended the run.
A session that already has messages skips initialization, so resuming one
opens the REPL.

Message contents retain their whitespace and are expanded when reached, using
the same [prompt expansion](inline-directives.md) as system text. In saved
sessions, every message and generated reply is saved before the next file expands, so an inline command
can inspect the preceding exchange through `%%CURRENT_SESSION_FULLPATH%%`.
They remain ordinary session history on resume; initialization is only applied
to conversations without prior messages. Interrupted setup retains its recorded
prefix as history. This applies to the REPL, `-p`, pipe
runs, and task agents. System text comes only from `prompt.md`, `env.md` and
files whose names end in `-prompt`, `_prompt`, `-env` or `_env` before `.md`,
symlinks included; any other filename, such as `01-notes.md`, is skipped.

### Benchmark mode

A `benchmark.md`, `N-benchmark.md`, or other filename ending in `-benchmark.md`
or `_benchmark.md` selects benchmark mode automatically for the resolved agent.
`js --agent codebench` runs its benchmarks rather than entering the REPL; the
explicit `js --bench codebench` form also works. Even an empty benchmark file
selects this mode (and reports no runnable benchmarks rather than entering the
REPL). Selecting a session resumes it through the normal chat or prompt path.
Explicit maintenance modes such as `--commit` retain their own behavior.
A benchmark's system prompt is the agent's own `*-prompt.md`/`*-env.md` files
only: JS.md and AGENTS.md instruction files are never loaded in this mode.

`--bench` takes a selector: comma-separated items, each `AGENT[:PICK]`. AGENT
is an agent id or a glob over ids matched part by part between the `/`s
(`benchmarks/*`, `benchmarks/web*`): every agent it matches that has benchmark
files, in name order; matched agents without any are skipped, and a glob that
leaves none is an error, as is a named agent without benchmarks. PICK is `NN`
or `NN..MM` (inclusive) by the number a benchmark's file name starts with;
`..` is the only range form, `03-06` is refused. A pick that matches no file,
or an agent whose files share a number, is an error. `--bench` may be given
more than once; every item runs one after another in the order given, with
the same model and flags, and an item after one of the same agent joins its
setup. The whole selector is resolved before anything runs (`bench.select`).

A saved run is a directory of its own in the start directory's project,
`bench-YYYY-MM-DD-HH-MM[-N]`, like a swarm run's (`session_store.RUN_KINDS`):
one chat per setup exchange and per benchmark, `<agent slug>-<file stem>`
(`-2` for a benchmark named again). Each chat ends with a `bench_result:` mark
holding its stats row (`memory.record_bench_result`). A run that ends with a
benchmark interrupted, failed or not reached prints
`Resume: js --bench SELECTOR ... --session bench-...`: the same command line,
the run named. Under `--session RUN` a benchmark whose last result is ok is
skipped and its row reused, one that has a chat without an ok result is
continued from that chat (its saved history and system prompt, in the
directory it worked in, with a `bench-resume` reminder when the history ends
on an assistant message), and the rest run fresh; under `BENCH_FRESH_DIR` the
run's directory is the one its chats worked in. A continued row has
`resumed: true`: its stats count only the calls made after the resume.

The user/agent setup exchanges run once, before the first benchmark. Each
benchmark then starts a fresh conversation from a copy of that setup
and sends the benchmark body as its user message, so every benchmark sees the
same context, including the reply of any setup user file that ran a live model
turn. Benchmark text expands after that setup. Conversations do not carry
across benchmarks. A benchmark's stats count only its own turn; when setup
called the model, its calls are reported once as a `setup` row (and a `setup`
key in `--stats-json`, or a `setups` list when the run set up several agents). Benchmark frontmatter may set `max_tokens`; `--max-out`
overrides it. Timing and token statistics are printed, with `--stats-json` and
`--stats-csv` available for reports (the CSV adds `agent` and `resumed`
columns). The setup and each case have a saved chat by default.
With `--no-save` the chats stay in memory and their JSON `session` fields are
null. Relative stats paths resolve from the run's starting directory.

System and user text expand against the same workspace that the shell tool
receives for that chat. Setup and cases each get their own tool context and
kernel lifetime.

`BENCH_FRESH_DIR` picks where a bench works. `off` is the run's directory (DIR
under `-C`). `run` makes `<time>-<agent>-<model>/` inside it and runs the setup
and every benchmark there; `benchmark` also gives each benchmark its own
`<NN-benchmark>/` inside that directory. js changes into each new directory,
expands the system prompt there, and `%%CURRENT_DIR%%` names it. Under
`-C` the jail stays DIR: browsers, package caches and tools kept in DIR are
shared by every run, and a benchmark's files stay out of the others' way.
Each `--stats-json` row carries its `directory`.

`js --loop 10`, `--loop 45M`, and `--loop 3H` repeat fresh invocations by
completed turns or elapsed time; bare `--loop` runs until Ctrl-C. Time limits
are checked between invocations, so an active turn finishes. Each child receives
the original options and working directory, excluding `--loop`. After a child
ends on `%%LOOP%%`, further children use fresh sessions as described above. Piped input is
replayed for every child. Without a prompt or benchmark, the loop supplies a
one-shot instruction to carry out the agent's assigned task, so it does not open
an idle REPL. A child whose user files end it on `%%HALT%%` ends the loop. A
counted loop stops on a failed child. Continuous and timed loops
retry failed children with backoff, stopping after five consecutive failures.

## Default Registry

`build_default_registry()` assembles tools in this order:

```text
fs_tools.py       file tools
shell.py          shell
fetch.py          fetch
web_search.py     web search, docs search and browse
jev.py            jev
terminal.py       terminal sessions
browser.py        browser probe
skill.py          skill
subagents.py      task
kernel.py         kernel (kernel_process.py is the program it starts)
toolbox.py        toolbox
js/swarm.py       swarm tools
generate.py       generate (js generate's pipeline, js/generate_cli.py)
```

The nearest layer defining a full agent ID supplies its whole directory.
An agent is no tool: the task tool runs the agents under `subagents/`.
Where an agent ID names a file or directory (its cache directory, its
subagent run directories, its workspace and log directories),
`paths.agent_slug` turns each `/` into `__` and `:` into `+`.

## Tool Context

`ToolContext` is mutable process-local state:

- `cwd`
- read limits and file size caps
- tool result and shell output caps
- fetch timeout
- vision enabled flag
- the read ledger (`reads`): what the files the model read held
- search cache

`run_turn_async()` hydrates the active context from `Config` each turn: the
`on_context` rows of `js/turn_settings.py` (`turn_settings.install`), agent id,
selected registry, and vision mode. In the REPL the Config itself is
re-projected from the live settings store before each turn
(`turn_settings.project`), so `/set` of any row takes effect on the next turn.

Child task contexts copy the parent's cwd, model and `on_context` rows
(`turn_settings.inherit`) but start with fresh read sets, snapshots, and
search cache. A subagent's Config is made from its parent's turn Config as it
starts and kept while it runs, so a `/set` of anything a turn reads reaches
the main agent's next turn and the agents started after it; `/set` says so
while subagents run (`settings.reach`).

The display settings (group `display`) are the operator's: every agent, at any
depth, reads one as it draws (`settings.display_value`), from the REPL's live
store (`repl.live_state` binds it) before its own, so a `/set` of one
reaches what each running agent draws next. A tool call shown
before such a `/set` is finished where it stands when it returns.

js has two looks, and `DEBUG` is the switch between them (`display.debugging`):
off, `console.ToolTrace` counts the calls between two things the agent says in one
row and keeps the reasoning in what Ctrl-O unfolds; on, every call is drawn whole, the
reasoning streams, and the run line, the call stats and the connection lines show.
The events of a turn carry its answer as `debug`, so `-p`, with no operator's store,
has the same two.

## Runtime Loop

`run_turn_async()` mutates the caller's `messages` list. It builds a provider `convo`
by prepending the system prompt to the current messages.

`run_turn_async` in `js/runtime.py` is the loop itself: set the turn up, then
per iteration call the model, record the reply, run the tool batch and record
its results. The parts it drives live in their own modules, which never import
`runtime`: `turn_stream` (events and the streamed reply), `turn_surface` (the
tool-surface journal), `turn_budget` (the SDK conversation and the context
budget) and `turn_call` (one model call and its recovery). Each has a unit-test
file of the same name. `turn_budget` takes the context-window lookup as a
callable, so `context_window.resolve_context_window` stays the one place it
is resolved, and `turn_call` reaches the model through
`model_client.stream_model_async` on the module.

The loop writes nothing to the screen itself. Every visible thing it produces
(tool calls and results, the run line, call stats, the answer and the
reasoning, notices) is an `OutputEvent` with structured fields, sent to
`Telemetry.sink`; `js/output.py` lists the events. Without a sink of its own a
telemetry uses js's console (`js/console.py`).
A program that sets `Telemetry(None, sink=...)` gets the events and js
prints nothing. Beside the text the model gets, read, edit, write, remove and
shell hand the screen their result as fields with `toolkit.core.view` (path,
text before and after, line numbers, exit code, stdout and stderr); the
tool_result event carries them as `view`.

1. Builds `ai` message and tool parts via `js/model_client`.
2. Calls `model_client.stream_model_async(...)` through `turn_call.ModelCaller`.
3. Streams events; `model_client` aggregates text, reasoning content, and fragmented tool calls.
4. Parses each completed tool-call argument string with `tool_args.repair_jsonish`.
5. Dispatches through `call_tool` (`js/turn_dispatch.py`) and appends tool-result messages.
6. Repeats until the model returns a stop: no count of calls or errors ends a turn.
7. A tool call made the same, with the same arguments, 3, 5 and 8 times in a row
   gets a reminder with its result saying so (`tool_calls.RepeatedCalls`); the
   call still runs.
The model-client stream scope owns HTTP response byte iterators for the OpenAI
and Anthropic SDKs. `stream_transport.py` closes each iterator before its pool
entry on normal completion or cancellation. This covers SSE termination before
HTTP EOF with httpx2 2.12 (upstream pydantic/httpx2#1195). Custom transports are
left as supplied. Recheck this adapter when upstream stream ownership changes.

The same wrapper carries the network channel. `stream_model_async` opens a
`NetCall` per request (`stream_transport.begin_call`); the response iterator
feeds the channel's handshake line, and a
`trace` request extension reports the TCP/TLS handshake as "connected" (the
first token stands in when the transport cannot say). Who is calling (main
turn, `Subagent N`, `Compacting`) is a context variable set by
`run_turn_async` and the compaction call sites. `run_turn_async` retries, so
the channel leaves its request failures to it (`NetRole.retries`): the one that ends
the turn is said by the turn's caller. The retry
itself prints a line (`retry.wait` emits `retry_wait`, a
`retry_tick` per second and `retry_done`; `retry_gave_up` with the last
failure when the budget is spent): the console prints the failure and the
wait, and counts it down on stderr under `-p` or on the status bar through
`TurnStatus`. After each
response `compaction.note_response` compares its cache-read tokens with the
previous response of the same conversation and model; a drop of more than 5%
and at least 2000 tokens prints one cache-break line. A compaction or
tool-result clearing resets that baseline, because the drop it causes is
expected; so does `/new`. A response without usage keeps the
baseline. The channel prints where the REPL installed a sink, and in a turn
of `js -p` what `DEBUG` asks for; elsewhere every hook is a no-op.

`run_turn_async` also starts a usage meter (`js/usage.py`, a context variable)
naming the session file and the `ToolContext.usage_chain` above it. Each
model call it makes, and each compaction summary made inside it, is charged
to those sessions; a summary made outside a turn is charged to the session it
compacts. The meter's callback adds the call to the turn's totals, which
`turn_end` carries, and hands it to the `event_sink` as a `usage` event.

Provider request retry:

- One place decides what js does about a failed request: `js/failures.py`,
  asked by `provider_errors.judge`, which `model_client.stream_model_async`
  calls on every error and `js generate` on a media endpoint's. The answer is
  retry, switch (the next model of the role) or stop, and stays on the error
  (`error.verdict`, and `is_retryable` for the retrying callers). The server's
  words come before its status: out of money, a limit that lasts for hours, a
  model that is not there or a parameter it does not take switch, on a 400 as on
  a 429; overloaded, rate limited or a connection that broke behind the server
  are retried; a request that is broken itself stops, since the next model would
  be sent the same. With no words js knows, 429, 502, 503, 504 and 529 are
  retried and every other status switches. An error event inside a stream that
  answered 200 counts as the status its type or `code` stands for. A network
  failure is retried: refused, past `CONNECT_TIMEOUT`, or a connection dropped
  before or during the reply. The phrase lists are Hermes Agent's.
- A limited subscription login (Codex, Antigravity, Claude) is sent nothing
  more, by no role, until the user types the next message or asks for something
  (`model_roles.limited`, `provider_errors.refuse_limited`): no retry,
  and a role's other entries on that login are passed over.
  Behind a proxy, or any server of the user's own, the model's name says which
  login it is (`failures.subscription`); js cannot see whether such a server
  has a login or a key. CLIProxyAPI itself sends a 429 again with its other
  logins (its `request-retry`) before js sees one.
- Whoever made the request says once what failed: the model, the server's words
  and what js does (`network_display.error_text`; `ROLE_MOVED` for the next
  model). The session keeps every try.
- Such a failure is retried up to
  `RETRY_COUNT_MAX` times (default 3). Each retry waits what the
  response's `retry-after-ms` or `Retry-After` header asks (seconds or an HTTP
  date), else a flat 8s by default (no jitter). A wait longer than
  `RETRY_WAIT_MAX` (default 120, 0 means no limit) fails the
  request at once. `_open_stream` sets the OpenAI and Anthropic SDK clients'
  `max_retries` to 0, so these retries are the only ones. The turn runs them
  itself (`turn_call.ModelCaller`), between overflow and max-output recovery; every other model
  request (compaction summaries, the login screen's test) goes through
  `retry.call` under the same budget.
- Three clocks bound a request (`retry.StreamLimits`, 0 is no limit for
  each). `CONNECT_TIMEOUT` (default 15) is the TCP and TLS handshake, laid
  on each request's httpx2 timeout by `stream_transport.own_responses`, which
  also clears the transport's read timeout. `_stream_async` runs the request
  under one `asyncio.timeout`: from the request being sent to the first
  response body byte it is `FIRST_BYTE_TIMEOUT` (default 0), the prefill;
  when it expires the request fails once with `FirstByteTimeoutError`, not
  retried. From the first byte on it is `STREAM_IDLE_TIMEOUT` (default 300),
  moved forward on every chunk the transport reads (SSE keep-alive comments
  included) and every SDK event; when it expires the request fails with the
  retryable `StreamIdleError`. Compaction's summary calls get the same clocks
  and the same retries. The wait for the first byte shows as `waiting for
  first byte 4m12s` on the status bar (`TurnStatus.waiting_since`) and,
  under `js -p` on a terminal, on its own stderr row
  (`stream_transport.FirstByteWait`).
- Context overflow has three separate recovery rounds, each followed by a new
  request. Recovery clears old tool results, then summarizes if needed. This
  also works after tool execution: only the rejected model request is retried.
- A reply the provider accepted although its reported input tokens exceed the
  window is a silent overflow: the provider cut the input to fit. So is a
  reply cut off by its cap with no output and an input filling 99% of the
  window. The window is the larger of the model's (`context_window.resolve_context_window`)
  and `CONTEXT_SIZE`, so a catalog that understates the window can be
  corrected there. A silent overflow spends an overflow round the same way
  and the request is sent again. When reply text is already on the screen or
  stdout, the reply is kept instead and the shed history serves the next
  request, so no reply is printed twice. The SDK's `input_tokens` already
  include cache reads.
- Unrecovered provider errors propagate to the caller.

Max-output recovery. A reply is cut off by its cap when a Responses stream marks
it incomplete with `max_output_tokens` or the SDK's finish reason is `length`
(OpenAI `length`, Anthropic `max_tokens`), and it has no tool call that can
run. Then:

1. Once per turn, the same request is sent again with
   `OUTPUT_TOKENS_RETRY_MAX` (default 64000) as the cap, held to the
   model's known output limit and to what the window leaves after the
   prompt. This happens only when that is larger than the cap the cut reply
   had, so a model already at its limit or a full window skips it. It is also skipped when reply text is already on the
   screen or stdout, since a resend would print it twice. The cut reply is
   replaced by the new one. If the provider rejects the larger cap,
   with a context-length error for one, the cut reply is
   kept after all, without shedding history; so it is when the larger request
   gets no reply until its retries are spent.
2. A reply still cut off is recorded, with any truncated tool call dropped,
   followed by a user message marked `resume_nudge` telling the model to
   resume. This repeats up to `OUTPUT_RESUMES_MAX` times per turn
   (default 3). After that the turn ends `incomplete`.

## Tool Dispatch

Tool call arguments arrive as JSON strings, often in fragments. The runtime
concatenates fragments by call id and repairs common JSON mistakes:

- outer JSON string that decodes to JSON
- trailing commas
- missing final `}` for object-shaped args

Unknown tool calls return an `ERROR` result naming available tools. A name a
proxy cloaked (`promote_shell`, `mcp__exile_poem__fs_search_placeholder`) is
repaired first: without its `mcp__<server>__` prefix, `_placeholder` suffix
and, if need be, its first `<word>_`, it dispatches when it names exactly one
published tool, and the telemetry records `tool_name_repaired`.

Tool errors are tracked per tool, as a count of the same error in a row
(numbers, paths and quoted text do not make two errors different). When one
error repeats `TOOL_ERRORS_MAX` times, the model is told once to stop retrying
that tool and change approach. A different error or a success starts the count
over. The turn goes on whatever the model does next.

## Task and Read-Only Parallelism

`task` calls from the same assistant turn are dispatched concurrently. The
other calls from that turn run in model order under a readers-writer rule:
read-only calls next to each other run together, up to
`PARALLEL_TOOLS_MAX` at once (default 8; 1 runs every call in turn),
and a call that writes runs alone, after every call before it. Read, read,
edit, read runs as [read ∥ read] → edit → read. Result messages are restored
to original tool-call order before being appended. See
[Dispatch Semantics](tool-system.md#dispatch-semantics) for which calls count
as read-only and how shared state is kept consistent.

Inside the `task` tool, multiple task strings run concurrently on the parent's
event loop. `SUBAGENT_WORKERS_MAX` caps the subagents running at once across
the whole process; a parent blocked on its children lends them its slot.
`SUBAGENT_TREE_MAX` caps how many start (`js/toolkit/subagent_budget.py`).
Cancelling the parent cancels
its foreground children in both the REPL and one-shot mode.

See [Subagents](subagents.md) and [The agent board](board.md).

## Images And Vision

`read` returns an image marker (`IMAGE_RESULT\t<path>\t<mime>\t<stub>`) when
the model is vision-capable; other tools return image or audio blocks. The
history record of the result (`tool_result_messages.tool_result_record`) keeps
the text and lists the media under `media.MEDIA_KEY`; the bytes are stored once
by content in `var/cache/images/<sha256>` and hard-linked into the chat's
`images/` when the record is appended (`js/media.py`), so the session file
stays small and every later request, resumed or not, sends the same bytes.

Image result shape (`history_record.history_to_ai_messages`):

- the tool-result message carries the text
- after the batch's tool messages, a user message per result carries a label
  naming the call plus a `FilePart` for each media part
- a text-only model gets a note that the image was dropped instead

## Built-In Modes

`--commit` (`js/commit_cli.py`) is a convenience wrapper around the
prompt-directory `util/commit` agent: it snapshots the worktree, then runs the agent.

## Commit Helper

`js.commit_helper` is a standalone CLI the `util/commit` agent shells out to for the
deterministic parts of committing: surveying repo state and splitting one file
across commits. These belong in code, not the model
(`js/commit_helper.py:1`). Its subcommands are `survey`, `stage` and `commit`;
each accepts `-C <dir>` / `--repo <dir>` (or `--repo=<dir>`) before the
subcommand to target a repo explicitly instead of the process cwd
(`_extract_repo`). With no repo flag the helper resolves `Path.cwd()`
(`_repo_path`).

`python -m js.commit_helper survey` prints one compact snapshot the agent reads
once instead of probing (`cmd_survey`). Its lines are `SURVEY_*` entries in
`js/messages.py`:

- `Branch:` line (`branch --show-current`, falling back to `Detached HEAD at
  <hash>` or `No commits yet`)
- `-- Status --`: raw `git status --porcelain` `XY path` rows, or
  `Clean tree. Nothing to commit.`
- the staged and the unstaged diff sections: per-tracked-file text diffs with
  every `@@` hunk numbered, each headed `### <path>: N hunks`. Only the
  unstaged heading names the `stage <file> <n[,n]|all>` form, since only
  unstaged hunk numbers address `stage`.
- `-- Untracked --`: `??` files, each with the `stage <p> all` hint, or `None.`
- `-- Recent log --`: `git log --oneline -8`, or `No history.`

The survey is deterministic: it only reads git state (status/diff/log), runs no
model, and does not mutate the repo. A file with no text hunks says so and
tells the agent to stage the whole file.

`python -m js.commit_helper stage <file> <hunks|all>` stages part of one file
(`cmd_stage`). `<hunks>` is a comma-separated list of the 1-based hunk numbers
the survey printed (e.g. `1,3`), or `all`:

- For a tracked text file, the named hunks are extracted from `git diff -- <file>`
  and replayed with `git apply --cached --recount`; output is
  `Staged <file>: hunks 1,3 of N`.
- `all` on any file stages the whole file via `git add -- <file>`.
- An untracked (`??`) file only accepts `all`; a hunk spec on it fails.
- Out-of-range hunk numbers, non-numeric specs and files with no pending
  changes each fail with exit code `2`; a `git apply` failure exits `1` and
  prints the `stage <file> all` fallback.

For a bare or unknown subcommand `main()` prints `COMMIT_HELPER_HELP` on
stderr and exits `2`; `-h` / `--help` prints it on stdout and exits `0`.
`stage` or `commit` with the wrong argument count exits `2`. A non-git
directory exits `2`; other git failures exit `1`.

## Error Boundaries

The runtime generally returns tool failures to the model as strings rather than
raising. Provider and harness failures raise to the CLI.

The CLI prompt mode catches runtime exceptions and returns exit code `1`.

The REPL catches runtime exceptions and keeps the REPL alive. Completed tool
work and partial replies are persisted; an unstarted prompt is discarded using
its current position, including after compaction has shifted the history.

## Operator Messages

The operator's messages are named `Message` entries in `js/messages.py`; code
passes the values for their holes (`msgs.say(msgs.MODEL_SET, model=m)`,
`msgs.warn(...)` for stderr, `.text()` for a string raised as exception text).
A banner entry prints behind the `BANNER` slot (`***` today); no template
spells the slot. Each entry is shown through its /fset format (`js/fset.py`):
its fields become the words `$0`, `$1`, ... and the format adds colour only
where it writes `%Cnn`; `defaults/etc/fset` draws a failure's glyph red and a warning's
orange.
`say` paints only a stream that is a terminal, so a pipe gets plain lines.

`Message.said(...)` is `.text()` that keeps its entry: a `str` whose `message`
and `fields` say what produced it. A REPL command returns its refusal that
way, and the REPL prints it through that entry's format, so a failed save
shows its red glyph and a usage slip shows none. `compact_now` returns its result the same way,
and `compaction.compacted()` tells a compaction from a skip by the entry.

The `/help` column (`CMD_*`), `js --help` (`SHORT_HELP`), every argparse help
and description (`OPT_*`) and argparse's own headings and refusal go through
entries too; `msgs.ArgumentParser` wires the last two. A setting's help stays
in `defaults/settings.json` beside its key. The commit helper prints its entries with
`.text()`, because the commit agent reads its output: no colour, no slot.
Tool results, tool descriptions and prompts are the model's text and stay
where they are.

`tests/test_messages.py` fails on a literal argparse help, description,
`parser.error` or command doc in `js/`, and on a setting doc with a paren
aside. It drives `--help`, `--help-full`, a bad flag, the `/tools` table, a
failed prompt directive and the commit helper, and fails when their output
carries a paren aside or one of `error:`, `warning:`, `js:`, `note:`, `(no `,
`knob` or `!!`.

## Backward Compatibility Policy

This project intentionally does not preserve old tool aliases. The canonical
surface is the contract: the tools `build_default_registry()` assembles, each
with its model-facing text in `defaults/etc/tool_descriptions/<name>.md`.

Tests should protect current behavior, not old names.


## Context-window resolution

Remote model context limits come from models.dev. Catalog refresh keeps release
dates alongside limits in the local SQLite cache. Exact provider/model IDs are
resolved first; routed prefixes and effort suffixes are normalized. Family
`latest` aliases select the newest matching release date while preserving
variant names. Manufacturer rows resolve equal-release reseller duplicates.
A family lookup is an estimate of an alias target, not router configuration.

Ollama, llama.cpp and vLLM can use their actual allocated context. Explicit
model overrides remain available. `CONTEXT_SIZE` applies one window to the
run banner and both automatic compaction paths;
`CONTEXT_SIZE_UNKNOWN` is the window assumed for unresolved models;
`defaults/settings.json` sets it to 1,000,000.

Both automatic compaction paths cap reply headroom with
`COMPACTION_REPLY_RESERVE_TOKENS` and reserve `COMPACTION_HEADROOM_TOKENS`.
Output truncation alone does not trigger summarization. Between-turn compaction
is awaited on the async CLI loop, so cancellation stops its provider request.
In-turn compaction
prints its reason and budget before summarizing; automatic compaction marks
retain phase, context-token count, window and effective input limit.


### Compaction records

Every compaction attempt js runs in a saved chat adds one mark to the chat's
`session.jsonl` when it ends: `event:{"kind":"compaction",...}`
(`compaction_attempt.attempt`, written by `memory.append_event`). It holds the
attempt's `id`, `operation` (`summary` or `tool-result-clearing`), model,
trigger, `stage` (`success`, `skipped`, `failure` or `cancelled`), a `detail`
line (the error, when it failed) and `elapsed_s`. A summary's mark also holds
what was kept (`keep_from`, `tail_tokens` and the size estimates), the hint
command's `guidance`, and the summarizer's `reply` with its finish reason, so a
reply that was refused can still be read. Replay skips the mark, and credentials in
URLs are masked. An automatic check that finds nothing to compact leaves none.

START and outcome notices carry the attempt ID. They
reach the caller's `emit` as `compaction_notice` events; `compaction.printing()`
is the `emit` js passes, which prints them as `*** Compaction ...` lines on
stderr and hands every other event on. The `compaction:` mark of a summary that
replaced the history carries that same ID as `trigger.attempt_id`.
`/set CONTEXT_SIZE N` immediately displays the effective next-request
window, and between-turn compaction reads the same live settings.

Overflow recovery and the turn's budget record `tool-result-clearing` attempts
too. After an overflow the trigger holds the provider's rejection and the retry
round, and the detail says how many results were cleared and how many characters
that saved. No eligible results is recorded as `skipped`; any following
summarization has its own attempt ID.

### Compaction commit and replay

In-turn budget recovery clears old tool results (`COMPACTION_KEEP_TOOL_RESULTS`
starts the retained-result count), summarizes the history before the current
user message, and, if the active turn itself is too large, summarizes its older
work while retaining a paired assistant/tool tail. Empty prefixes and
summary-only prefixes are not summarized. The order depends on the prompt cache.
When the last request is at least `COMPACTION_CACHE_TTL` old (default 300,
0 = always), or the provider has already refused the request, clearing runs
first. While the cache is warm, the summary of earlier turns runs first, and
clearing runs only if that summary did not bring the request under budget.
Clearing always runs before the current turn is summarized, because that summary
rewrites the whole history too.

`COMPACTION_FAILURES_MAX` (default 3) automatic summaries that fail in a
row pause automatic compaction, in-turn and between turns, and print one line
saying so. One budget check makes at most one failed summary attempt. While
paused, tool-result clearing still runs, warm cache or not. A successful
summary, such as a manual `/compact`, resets the count and resumes it.
Both trigger paths use current provider-anchored input plus generated output;
output-only usage falls back to estimation. Small windows share the same capped
reserve and buffer calculation.

When the summarizer reuses the cached request, it sends the original messages.
When that request is refused for its size or shape, or its answer is no
summary, the fallback builds a plain-text transcript with one `[User]`, `[Assistant]`,
`[Assistant tool calls]` or `[Tool result name]` paragraph per message inside
`<conversation>`. In this transcript, tool results, tool-call arguments and reasoning longer than
`COMPACTION_SUMMARY_RESULT_CHARS_MAX` (default 2000, 0 = whole) keep their head
and tail. When the prefix starts with an earlier `<compaction-summary>`, that
summary goes in `<previous-summary>` and the model is asked to update it with
the new messages, so a second compaction carries the first one forward instead
of summarizing it as conversation. A re-attached files message is reduced to its
paths.

Summary overflow partitions the source and summarizes both halves, with bounded
split depth. The previous summary travels with the older half only. A failing partition, blank response, or incomplete response leaves
the source history intact. The proposed replacement must shrink the history;
optional file reattachment is omitted if it consumes those savings.

Pending messages are journaled before a compaction mark. The mark carries any
reattached files, and clearing mutations are journaled as replacements. CLI and
child-agent persistence compare the current live history with replayed history,
append changed suffixes, and retain original records in the archive. Cancellation
uses current user position rather than a pre-compaction list offset.

`tests/compaction_harness/` contains standalone adversarial runners: scripted
provider-boundary failures and a loopback HTTP/SSE server exercising the actual
SDK adapter. See [Compaction adversarial audit](compaction-adversarial-audit.md).

### Idle cache keepalive

`js/cache_keepalive.py`. Every model call of a turn records the request it
sends on its ToolContext (`cached_request`): messages, tools, route, effort,
sampling, headers, cache key and the usage meter, everything but the
callbacks and the output cap; one that fails puts back the request before it.
While the REPL waits for input, a loop beside
the input line looks every 5 seconds. At 90% of `COMPACTION_CACHE_TTL` after
the cache was last read (at least 10 seconds before it runs out) it resends
the main context's recorded request with `max_output_tokens=1`. The replay is
the same prefix the provider cached, so it is a cache read that renews the
entry; it bills that read plus one output token, charged to the sessions the
request was charged to. It prints nothing (`output.Unattended`),
but for one line when it fails with 401, 402, 403 or no login: what only the
user can put right.
A refresh sets `last_request_at`, so compaction ordering sees a warm cache.
The status bar shows the next refresh as `STATUS_KEEPALIVE`.

Only models whose ID contains `claude` are refreshed. On the Anthropic wire
they also need `ANTHROPIC_PROMPT_CACHE` on. The replay drops raw output-cap
overrides so the one-token cap reaches the endpoint. CLIProxyAPI adds the
cache breakpoints itself to a translated Claude request (system block and
last message) and, on an OAuth login, gives
them the 1h ttl, so there `COMPACTION_CACHE_TTL 3600` matches what the
provider does and costs one refresh an hour. A request with `THINKING_BUDGET`
or raw enabled thinking is not replayed: a one-token cap changes the budget,
and a thinking change invalidates the cached messages. OpenAI caches automatically, keeps entries
for a retention it decides, and its Responses API takes no output cap under
16, so no GPT route is refreshed.

Refreshing stops for the rest of the idle stretch when the session has been
idle `CACHE_KEEPALIVE_IDLE_MAX` seconds (0: no refreshes), when a refresh reads
less than half its prompt from the cache (including cache writes in the total
prompt size), when a refresh fails, when the cache had already run out (the
machine slept), and when the live model or
provider changed. If the cache expires before the idle limit, the original
compaction deadline still applies. A history rewrite (`compaction.history_rewritten`) forgets
the recorded request. A turn records a new one and starts a new stretch.

At the idle limit, with `CACHE_KEEPALIVE_COMPACTION` on and the last
context at least `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN` tokens, the keepalive
queues `conversation.idle_compact_async` on the turn queue, where it runs as a
turn does (^C cancels it) and summarizes the history, so the request that ends
the idle stretch writes a small prompt. With `COMPACTION_REUSE_CACHE` enabled and matching history and route, the
summarizer can replay the conversation prefix. It uses a plain-text transcript
when replay is unavailable. Cache expiry can change the cost of replay.
