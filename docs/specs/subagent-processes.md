# Plan: run each subagent as its own OS process, with the REPL only showing them and talking to them

Nothing is built and no files were changed. Code refs are against `~/js` main at `725d1a4a`. That branch moved while I read it (two commits landed), so treat the function names as stable and the line numbers as approximate.

Verified this run:
- Three suites pass at HEAD: `uv run --extra test pytest -q -n0 tests/test_subagent_windows.py tests/test_task_background.py tests/test_fan_out.py` → 65 passed in 11.35 s.
- Importing `js.runtime`, `conversation`, `subagents`, `registry` and `run_assembly` takes 0.59 s and 73 MB max RSS.
- Live `python -m js -p` processes in `ps` sit at 88–130 MB RSS.

The owner's profile `/tmp/ape-lag.txt` is a py-spy collapsed stack file with only 45 samples, so the shares below are rough:

| Where the REPL loop spent its samples | Samples |
|---|---|
| Subagent turns on the REPL loop | 15 |
| prompt_toolkit rendering | 22 |
| Subagent markdown refresh on the loop | 5 |
| Filesystem `stat` calls (`registry.dispatch_registry` → MCP `control_tools` → `load_description` → `paths.find`) | 5 |

*Inferred*: moving workers out removes their streaming, markdown parsing, tool threads and GIL contention from the REPL, but not the cost of drawing the windows on screen. Step 0 measures whether that is enough.

---

## 1. How it works today (what the change touches)

**The `task` tool and one worker's run**: `js/toolkit/subagents.py`
- `SubagentAssembly` (56–65): its `worker` field (61) is the seam that runs one subagent. The default is `_run_one_task_async`; tests swap in their own via `SubagentAssembly(worker=...)` (`tests/test_fan_out.py:31`, `test_subagent_defaults.py:346`, …).
- `window_opener` ContextVar (92); process-wide `_running` count (98–118), read by `/set` in `repl_settings_commands.py:342` (`_say_reach`).
- `_child_context` (292): per-turn settings come from `turn_settings.inherit`, plus depth, tool ceiling and assembly.
- `worker_session` (334): the exclusive `oslock.hold_chat` on the worker's chat.
- `_agent_cfg` (354): child config and session reservation (`claim_subagent`, the latest pointer).
- `_run_one_task_async` (396–702) does all of this, in one process:
  - **Settle** (412–479): `load_spec`, `choose_model`, `route`, `_agent_cfg`, effort layering.
  - **Setup**: `task_jobs.claim_worker()` (481); session lock (482); prompt `expand` (runs `!{sh}`); registry select; place note from tree budget numbers (495); `usage_chain` (504); `record_session_start(..., job_id=handle)` (513); `kept_system_prompt` (518, the prompt-cache guarantee for resumed chats).
  - **Window**: opened via `window_opener` (529); `job_worker.messages/context/...` set (543); `subagent_start` emitted (550); `board.opening`, `board_watch.watch` (552); window telemetry (557).
  - **Steers** joined (596): window lines, worker inbox and pause, and `board_steer`, which gets completion notes and tool pickups.
  - **Turns**: first turn (607); the after-answer loop (614–626) uses `hold`, `finished()` (`task_jobs.completion_notes(owner)`), `_waited_on(owner)`, `subagent_gate.lend_slot`, `take_inbox(last=...)`.
  - **End**: `subagent_end` (639); `window.finished(resume)` with an in-process resume closure (650–659); `observer.observe` (663); result share and cap (680–702).
- `_fan_out` (756, `sup.spawn_from_thread` 773) and `_fan_out_async` (799, `sup.spawn` 814): every worker is a "subagent" job on the REPL's loop.
- `_prepare_fan_out` (854): picks the worker seam (921), builds the full registry (934); `_gated` (940) takes the gate (945).
- `_handle_action` (1230), `task_async` (1386), `_until_done_or_told` (1480, cut-short via `board.until_message`), `dispatch_fan_out_async` (1522).

**The tree**: `js/toolkit/task_jobs.py`
- `Worker`: `send` (254, a board file); `take_inbox` (263, under `_inbox_lock`, flips `reading`); `steer` (276); `hold` (288, pause, lends its gate slot); `stop` (304, cancels its asyncio task); `track_usage` (332, reads in-memory `usage.totals`); `run` (407); `_finish` (448).
- `CURRENT_WORKER` / `claim_worker`; `listener` (610, the REPL's wake hook); `adopt_interrupted` (678); `_settle` (741).
- `open_job` (773; seats joined at 815); `start` (859; `sup.spawn` 902, daemon-thread loop without a supervisor 935); `kill_tree` (968); `pause_tree` (1004); `completion_notes` (1133).
- Related files: `task_tree.py:95–130` reads `worker.context.turn_status`, `asking`, `paused`/`held`; `subagent_budget.py` (tree cap, `admit` under the jobs lock); `subagent_gate.py` (`GATE`, `Slot`, the `SLOT` ContextVar, `lend_slot`, all in-process); `task_records.py:276 adopt` (interrupted workers rebuilt from chat records); `observer.py:90 pending`, `104 observe` (an in-process thread and counter).

**Scheduling and screen**
- `js/supervisor.py`: one asyncio loop and a registry of tasks.
- `js/repl.py` (`Repl.run`):
  - Thread pool of 32 (`ThreadPoolExecutor(max_workers=32)`).
  - `window_parent_context` / `OwnerSeat` (1151); `AgentsView(task_jobs.jobs(...))` (1156); `wake` (1164) and `task_settled`/`listener` (1168–1173, SUBAGENT_WAKE); `board.open_main` (1177).
  - `wind_down` (1344); backstop cancel of every job on exit (1496); `task_records.adopt` at start (1577).
  - `_status_bar_line` reads the shown window's `context.turn_status`, `last_prompt_tokens` and `context_tokens`.
- `js/subagent_windows.py`: `SubagentWindow` (103):

  | Method | Line | What it does |
  |---|---|---|
  | `telemetry` | 165 | `screen.drawing_into` |
  | `writing` | 172 | aims prints at the window |
  | `steer` | 196 | lines typed in the window |
  | `finished` | 204 | keeps the in-process resume closure and `chat` |
  | `chat_config` | 223 | |
  | `set_model_config` | 234 | mutates `chat.cfg` |
  | `start_compact` | 251 | in-process compaction |
  | `send` | 283 | |
  | `_launch` | 302 | `/window new` |
  | `_turns` | 334 | |
  | `cancel` | 354 | cancels the task |

  `SubagentWindows.open` is at 396 and `window_of` at 583.
- `js/screen.py`: the writer seam is `ScreenReasoningDisplay` (647), `ScreenLive` (670), `reply_display` (696), `ScreenExchange` (709), `_ScreenStdout` (745), `drawing_into` (786). Each method marshals a call with string arguments onto the loop, and that is all a window ever receives. `Display._refresh` already skips when its window is hidden (`display.py:649/686`).

**Cross-process pieces that already exist**
- `js/board.py` and `js/swarm.py`: seats, inboxes and the log are files, so `send`, `post` and `ask` already work across processes. `open_main` (93) names the room with the pid; `join` (142); `notes` (226); `ask` (234); `until_message` (248); `digest` (315). `swarm.Agent()` joins and starts a pulse thread, so a second `Agent` object for the same seat in another process is fine; swarm runners do exactly that.
- `js/swarm_run.py`: swarm agents do run as processes, but up to 16 agents share one runner process (`AGENTS_PER_PROCESS`), events are JSON lines on stdout (`AgentEvents`, 184), there is a control pipe, and the REPL never shows them. Reusable patterns: `Runner.run_agent` (499: context, Conversation, `kept_system_prompt`, session lock, `close_child_tools`), turn cancel (`act`, 438), `_end_runners` (677).
- `js/repl_benchmark.py`: the closest precedent. It runs a child process for a window: `_payload` (40) ships sources, options, live settings, the jail workspace, endpoint env and isolate over stdin; `_work` (133) rebuilds config, fset and jail in the child; `_stop` (110) sends SIGINT to the group, then SIGKILL to the group and its descendants.
- `js/usage.py`: `charge` (282) adds to in-memory `_TOTALS` and appends a `usage` record to every session in the chain, including the parent's `session.jsonl`.
- `js/jail.py`: the jail is per Python process, not an OS namespace. `enter` (1253) makes a new private /tmp for each pid, runs a bwrap self-test and registers an atexit cleanup (1292).

---

## 2. Design

### 2.1 Process model
- **The REPL is the hub.** The tree (`task_jobs`), the task tree text, the budget, the gate, board seats, windows, the agents pane and SUBAGENT_WAKE all stay in the REPL, unchanged.
- **One OS process per running worker**, at every depth, started by the hub with `sys.executable -I -m js.worker_main`, `start_new_session=True`. The worker's cwd is its context cwd and its stdout/stderr go to `<worker chat>/worker.log`.
- **Queued workers have no process.** The hub takes the gate in `_gated` before it spawns, so SUBAGENT_WORKERS_MAX still counts processes.
- **The hub spawns nested workers too.** A worker's `task` tool is an RPC to the hub, which runs today's `task_async` for it. Tree caps, depth caps and the gate stay in one place, and a kill walks one tree.
- **The seam** is `SubagentAssembly.worker`. The REPL installs `worker_hub.run_worker` when `SUBAGENT_PROCESS` is on. Its signature matches `_run_one_task_async`: it spawns, relays and returns the worker's result string or `WorkerFailure`. `Worker.run`, `_gated`, `start` and `_fan_out_async` stay as they are.
- **Rejected alternatives:**
  - *Swarm runners with many agents per process*: they reproduce the GIL fight inside each runner, a kill is not a process kill, and one crash takes several workers.
  - *A separate hub daemon owning the tree*: reload would be free, but the 10 Hz reads by the status bar, agents pane and windows would all become IPC, and the daemon itself would need reloading.
  - *Each worker spawning its own children*: the tree view, the caps and kill would all need relaying up the chain.

### 2.2 Channel: one Unix socket per REPL, JSON lines
- **Path**: `var/boards/<room>/hub.sock`, the socket file itself 0600 (the hub makes the directory 0700 when it has to make it; the room's directory is the board's). If the path exceeds `sun_path` (107 bytes), fall back to `$XDG_RUNTIME_DIR/js-hub-<pid>.sock` (`-<n>` for a later hub in the same process), or to a fresh 0700 `mkdtemp` directory when there is no usable `$XDG_RUNTIME_DIR`.
- **Payload**: one JSON object on the child's stdin, then EOF (the repl_benchmark pattern). It carries the socket path and a per-worker token. It is never put in env or argv, because tools inherit env and `ps` shows argv.
- **Framing**: newline-delimited JSON `{"t": type, "id": n?}` with a protocol version in `hello` (`worker_wire.PROTO`; the hub takes `PROTO_MIN..PROTO`). A message with an `id` is a request, answered by `{"t": "reply", "id": n, ...}` or `{..., "error": why}`; each side numbers its own requests. Unknown types are ignored, so changes stay additive; an unknown *request* gets an error reply, so its sender does not wait forever. Messages without an id are handled in order (screen ops stay ordered); each request runs as a task of its own. A line is capped at `LINE_MAX` (16 MiB): `Channel.send` refuses a longer one with WireError, and a reader drops it whole without buffering past the cap and goes on at the next line.

Why a socket and not the alternatives:

| Option | Why not |
|---|---|
| stdin/stdout pipes | (1) A pipe is tied to the REPL's process image. The reload bonus and crash recovery need a channel a new REPL can re-attach to. A socket allows reconnect. Fd inheritance across `execv` cannot rebuild asyncio transports. (2) A stray `print` or a tool's child writing to fd 1 would corrupt a stdout protocol; swarm_run has to guard against this with `AgentStderr` and `suppress_output`. |
| The board's files | 0.25 s polling (`POLL_S`) and one file per message cannot carry 10–20 Hz screen ops from 19 workers. The board keeps doing what it already does across processes: post, ask, inbox and the log. |

**Security**: jailed tools cannot reach the socket. `~/.js` is in JAIL_HIDE, and the Landlock socket guard refuses unix sockets made outside the jail. Unjailed tools of the same user could connect, but cannot pass `hello` without a token.

### 2.3 What crosses the process boundary

**Payload (hub → worker, stdin)**:
- `mode`: `task`, `turn` (a line typed in a finished window) or `compact`.
- Bootstrap, from the extracted `child_run.payload`: home, isolate, InvocationSources, RunOptions, live settings (`state.settings`), endpoint env, jail workspace {root, added binds, **the REPL's private dir** and the jail's `entered` time} (`jail.child_workspace(share_tmp=True)`; `entered` keeps the same `.js/` layers guarded read-only in the worker as in the REPL).
- `plan` (a `ChildPlan`): idx, total, prompt, agent_id, handle, owner (the parent's `task_owner`), depth, wire-encoded child `cfg` (already routed and effort-layered), `reasoning`, `model_from`, `effort_from`, `resumed`, `why`, place-note numbers (left, held, cap, parent agent and depth, depth max), seat {room, name, prefix, up, live}, `usage_chain`, context settings (`turn_settings.inherit`), `tool_ceiling`, result share {`max_tool_result_bytes`, share flag}, `hooks` (does the hub have a tool_call handler), and window {columns, shown} or null.

**Worker → hub** (`req` messages get a `reply` with the same id):

| Type | Purpose |
|---|---|
| `hello` {token, pid, proto, last_acked_seq} | auth and (re)attach |
| `started` {launch fields only the worker knows: tools, session, route, effort} | hub merges its own fields (kind, label, handle, path), fills `Worker`, opens the window, emits `subagent_start` in the parent's output context, replies with the window number |
| `ops` {seq, [[op, args...]...]} | screen ops, batched at most every 50 ms; consecutive `append`s to one target are merged |
| `status` {turn_status fields, context_tokens, last_prompt_tokens, last_cached_tokens, asking, held} | at most 4 Hz, only on change |
| `record` {assistant content + tool calls} | feeds `Worker.messages` for `detail`, `latest_text`, `tool_calls` |
| `usage` {call, own totals} | see 2.7 |
| req `boundary` | at each tool boundary: returns window lines, inbox message, completion notes for its own jobs, paused flag |
| req `last_read` | the hub runs `Worker.take_inbox(last=True)` under its lock, so `send` and the final read stay atomic |
| req `waited_on`, req `unread`, req `notes` | |
| req `lend` / `take_back` | the gate slot |
| req `hook` | parent's `tool_call` vet, only when `hooks` is true |
| req `task` | nested tool calls |
| `ended` | `subagent_end` fields |
| req `result` | {text} or {failure}; held until acked: the hub's reply is the ack |
| `observing` / `observed` | |

**Hub → worker**: `welcome` {proto, columns, shown} or `refused` {why} then close (the answer to `hello`), `size`, `shown`, `line` (a line typed in its window), `pause` {on}, `cancel`, `charge` {call} (usage forwarded to the session this process owns), `invalidate_search`, `notice` {a subagent_start/end of its own child, drawn in its own stream}, `set_route` (`/model` in its window), `display` (fset changes), `reply`, `reload`.

### 2.4 Splitting `_run_one_task_async`
- **Hub half `plan_child(...) -> ChildPlan`** (412–479): spec load, model choice, route, `_agent_cfg` (reserves the chat, so `Worker.session_file` and the log path are known before the spawn), effort layering. Errors such as "could not load agent" stay synchronous and cheap.
- **Worker half `run_child(plan, parent: ParentLink, windows: WindowLink)`** (481–702): lock, expand (`!{sh}` stays out of the REPL), registry select (from `build_default_registry(prompt_roots, flags=())`, as hub line 934), place note, `kept_system_prompt`, Conversation, turns, board posts, observer, result assembly.
- **`ParentLink`** is what the run asks of its tree: `handle`, `seat`, `owner`, `hold`, `steer`, `take_inbox(last)`, `notes`, `waited_on`, `unread`, `lend_slot`, `started`, `ended`, `record`, `usage`, `observe`. It has two implementations:
  - `LocalParent` wraps today's `Worker` and module functions, so in-process behaviour is unchanged.
  - `RemoteParent` turns each call into a message or RPC.
- **`WindowLink`**: `LocalWindow` wraps `SubagentWindow`; `RemoteWindow` holds the op-serializing adapters.
- **The gate across processes**: `subagent_gate.lend_slot` delegates to the `SLOT` object when it has its own `lend` method. The worker's `RemoteSlot` does an RPC; the hub keeps the real `Slot` for each worker. `bus_tools._ask`, which lends inside the worker, then works unchanged.

### 2.5 Windows and views: what each shows and where it reads from

| View | Source |
|---|---|
| Subagent window scrollback | The worker renders with today's Display, ToolTrace and fset code, then sends the exact `ScreenLive`, `ScreenExchange`, `ScreenReasoningDisplay` and `_ScreenStdout` calls as ops. The hub applies them to the same `Scrollback` methods. Width-dependent wrapping of spans stays in the hub (`AnswerSpan.render(width)`). Committed ops are also appended by the worker to `<chat>/screen-ops.jsonl` for replay after a reload. Ephemeral ops (`answer_update`, `exchange_update`) are sent but not logged. |
| Hidden windows | The worker is told `shown=false`, so `Display._refresh` does not run and no `answer_update` is sent. Commits, exchanges and reasoning still go, merged per 50 ms batch. |
| Status bar in a subagent window | A hub-side `RemoteContext` (a `TurnStatus` updated from `status`, plus token fields and the worker's `config` from `started`) is set as `Worker.context` and `SubagentWindow.context`. `time.monotonic` values are shipped raw: same host, CLOCK_MONOTONIC. A one-line test should assert this. |
| Window list, labels, `/window closed` | Hub objects, unchanged. |
| Agents pane | `task_jobs` in the hub, `board.Recent` (board log file), `window_of`, all unchanged. |
| Board panel | The board log file, unchanged. |
| Main window | The main agent's turn still runs in the REPL. Subagent start and end lines are emitted by the hub from `started`/`ended`. For a nested worker, its parent worker gets a `notice` and draws it in its own stream, keeping order and its `screen.log`. |
| Line typed in a running worker's window | Stays in `SubagentWindow.inbox` in the hub and is handed over in the `boundary` reply. |
| Line typed in a finished worker's window | Starts a `mode=turn` process on its session, on the window's route, with no tree node (today's semantics). |
| `/compact` in a window | `mode=compact` process. |
| `/model` in a window | `set_route` if the worker runs, else stored for the next process. |
| Benchmark window | Already a child process; unchanged. |

### 2.6 How the task tool's actions and controls map

| Action | Hub | Worker process |
|---|---|---|
| run (any depth) | `_prepare_fan_out`, `open_job` and budget as today; the worker coroutine is `run_worker`. From a worker, the RPC is split into `open` (returns `tN`) and `await tN`, so it can be re-sent after a reload. | Spawned after the gate grants a slot. |
| list, poll | Unchanged, using fields kept current by `status`/`record`. | |
| wait | Unchanged hub-side. Foreground `wait` from a worker is an RPC that runs under that worker's `Slot` (lent as today). | Blocks on the reply. |
| send to a running worker | `Worker.send` writes the board file, as today; `reading` stays correct because the last read runs in the hub. | Reads it at its next `boundary`. |
| send to a finished worker | `_Resume` → a new job → a new process on its session. | |
| kill | `kill_tree` → `Worker.stop` cancels the hub coroutine, which sends `cancel`. It waits up to `KILL_GRACE_S` (5 s) for the process to exit, then SIGTERMs the process group, and after `TERM_WAIT_S` (1 s) SIGKILLs the group and its descendants; a worker that has not said `hello` yet is not told `cancel` and goes straight to SIGTERM (repl_benchmark `_stop` pattern, `capped_process.descendants`). | Cancels its turn task: the partial reply is kept, the session saved, tools closed (today's cancel path). |
| pause, resume | `pause_tree` sets `Worker.paused`, and a setter sends `pause`. When `status.held` arrives, the hub lends the worker's slot until resumed. | Holds at its next boundary and reports `held`. |
| resume of interrupted workers | `task_records.adopt` and `_restart` unchanged; they read chat records written by the worker (`record_session_start` with `job_id`). | |
| Esc/^C in a window, `/window kill` | `SubagentWindow.cancel` cancels the hub task, which follows the kill path. | |
| `/agents send` from the owner | Unchanged (`sender="owner"`). | |

### 2.7 Cross-cutting concerns
- **Usage and cost.** Rule: *one writing process per session file*.
  - A worker charges its own session.
  - Its `usage` message carries the call; the hub charges the main session and keeps the worker's own totals for `Worker.usage()`.
  - For an intermediate ancestor (a depth-1 worker whose depth-2 child made a call), the hub sends `charge` to that ancestor's process if it is alive, and otherwise writes the file itself, since the owner has ended and its lock is free.
  - Result: `/cost`, the status bar and the totals a resumed chat reads match today.
- **Prompt cache.** Resumed workers send the recorded system prompt (`kept_system_prompt`, worker-side), so the prefix holds. A fresh worker builds the same bytes from the same inputs, which is pinned by the parity test in step 4.
- **`-C` jail.** A new `jail.adopt(workspace)` in the worker reuses the REPL's **private /tmp** directory: no new mkdtemp, no self-test, no atexit cleanup, no `clear_stale`. Main agent and workers keep one `/tmp`, as today. `/add` binds made after a worker starts reach it as a `jail_add` message (step 7).
- **Hooks.** A subagent answers only to the parent's `tool_call` hooks (`RefusableOnly`), which are always the REPL's table. When the hub has such a handler, the worker sends `hook` for each call and the hub runs it. `approve` is only set by library callers, so a context with `tool_approval` set stays in-process.
- **Observer.** Runs in the worker after `result`. `observing`/`observed` drive a hub-side count behind `observer.pending(owner)`, and process exit clears it. The worker exits once its observer thread ends.
- **SUBAGENT_WAKE and completion notes.** Background jobs settle in the hub (`_settle` → `listener`), unchanged. A settle for a worker-owned job pushes `invalidate_search` and is picked up at that worker's next `boundary`.
- **Tree limits.** Enforced only in the hub (`subagent_budget.admit` under the jobs lock, `_depth_cap`). Place-note numbers ship in the plan.

### 2.8 Exit, crash, reload
- **REPL exit** (recommended default; question Q1): send `cancel` to all workers in parallel, wait once for `KILL_GRACE_S`, then SIGTERM and SIGKILL the rest. Sessions are saved, and the next resume lists them as interrupted. This matches today's backstop at `repl.py:1496` and is bounded.
- **REPL crash (kill -9).** Workers see EOF and try to reconnect for `SUBAGENT_RECONNECT_WAIT` (new setting, default 60 s). They then cancel, save and exit, ending as interrupted. No orphan keeps spending money.
- **`/reload`** (a new turn-state command, refused while the main turn runs):
  1. The hub writes `hub-state.json`: room and socket paths, the main `task_owner`, `_SEQ`, the job and worker skeleton (ids, owners, parents, labels, agents, result paths, delivered/noted flags, plans of still-queued workers, tokens, pids), windows and closed windows, observer counts, the jail private dir.
  2. It sends `reload`; workers keep running and buffer what they send.
  3. It runs `os.execv` (the `exec_session` pattern) with `--session <main chat>` and the state file. The pid stays the same; atexit handlers do not run, so the board room and the jail private dir survive.
- **After the re-exec**, the new REPL:
  - rebuilds `TaskJob`/`Worker` shells;
  - rebinds the socket;
  - takes worker `hello`s with `last_acked_seq` and re-sent pending RPCs, which are idempotent by id;
  - takes held `result`s;
  - rebuilds each window from `screen-ops.jsonl`;
  - recounts the gate.

  Workers keep running their old code until they end; new and resumed workers start on the new code.

---

## 3. Steps

Each step lands on its own worktree branch. Each ends with `just lint`, the focused tests below (`uv run --extra test pytest -q -n0 …`) and `just test`. The REPL stays on the in-process path until step 8 flips the default, so it is usable after every step.

**S0. Lag benchmark.** Can run in parallel with everything.
- Files: `bench/swarm/fake_llm.py` gets a `--fan-out N` mode: when it is offered `task` in a main-agent request, it answers with one `task` call of N tasks, and subagent requests stream long replies with tool rounds. New `bench/swarm/repl_lag.py` drives a real `js` REPL in a pty (pattern: `defaults/skills/js-repl-screen/examples/drive_repl_pty.py`) pointed at the fake endpoint, types a character every 100 ms, and reports p50/p95/max keystroke-to-echo latency for N = 0, 8, 16.
- Done: run it on yoda with `SUBAGENT_PROCESS` off and record the baseline in `bench/swarm/README.md`. No GPU.

**S1. Split the worker body behind seams, no behaviour change.** Parallel with S2 and S3.
- Files: `js/toolkit/subagents.py`: `ChildPlan` (JSON-able dataclass), `plan_child`, `run_child`, `ParentLink`/`LocalParent`, `WindowLink`/`LocalWindow`; `_run_one_task_async` becomes `plan_child` followed by `run_child(..., LocalParent, LocalWindow)`. `js/toolkit/subagent_gate.py`: `lend_slot` delegates to a slot object that has its own `lend`.
- Tests: every existing suite passes untouched: `tests/test_fan_out.py test_task_background.py test_task_tree.py test_task_kill_finished.py test_task_wait_zero.py test_subagent_windows.py test_window_*.py test_observer.py test_board.py test_task_records.py test_subagent_*.py test_subagents_*.py`. New `tests/test_child_plan.py`: a plan from `plan_child` survives `json.dumps`/`loads` unchanged.

**S2. Child bootstrap and codecs.** Parallel with S1.
- Files: new `js/child_run.py` (`payload()`/`rebuild()`, extracted from `repl_benchmark._payload/_work`; repl_benchmark switches to it); new `js/config_wire.py` (`encode`/`decode` of `Config`: Path, tuple, int-keyed dict and read-only mapping tagging; `mcp` sent whole, not re-resolved, since a run can drop its servers (exact tool surface) or add an ACP client's, which its settings do not say); `js/jail.py` `adopt(workspace)`.
- Tests:
  - `tests/test_repl_benchmark_window.py` passes.
  - New `tests/test_config_wire.py`: field-by-field equality, `compare=False` fields included, for a `from_env` config with a `/set` layer, a routed model with headers, `prompt_roots` and a devnull session.
  - `tests/test_jail.py::test_adopt_shares_private_tmp` (skip without bwrap): a file the parent jail writes to `/tmp` is visible to a shell run by a child process that adopted the jail; no self-test or cleanup runs in the child.

**S3. Wire protocol, hub and worker entry skeleton.** Needs S2; parallel with S1.
- Files: new `js/worker_wire.py` (framing, version, `Channel` with request ids, size cap); new `js/worker_hub.py` (`Hub`: unix server, spawn with injectable `argv`, token map, per-worker reader, cancel, TERM and KILL with descendants, log file, path fallback); new `js/worker_main.py` (payload → bootstrap → connect → mode dispatch); new `tests/fake_worker_entry.py` (patches `model_client.stream_model_async` from a script file named in the payload, then calls `worker_main.main`).
- Tests:
  - `tests/test_worker_wire.py`: partial lines, oversized line refused, unknown type ignored.
  - `tests/test_worker_hub.py`: a wrong token is refused; `cancel` makes a worker exit within grace; a worker that ignores cancel is SIGKILLed together with a grandchild `sleep`; the socket path falls back when it is too long.
- As built:
  - **Payload**: `{**child_run.payload(...), "mode", "cfg": config_wire.encode(cfg), "hub": {socket, token}, ...}`; `Hub.spawn` adds `hub`, the caller the rest. `cfg` sits beside the mode's own fields rather than inside `plan`, because every mode (`task`, `turn`, `compact`) runs on one. The worker does not re-layer it with `Child.layered`: that re-projects the turn settings from `settings` and would undo a task call's effort. It only binds `fset` to `cfg.settings` and enters the jail (`Child.enter_jail`, adopting under `share_tmp`).
  - **Modes**: `worker_main.MODES` is empty here; S4 adds `task`, S5 `turn` and `compact`. A payload naming a mode the worker lacks gets the failure `ERROR the worker process has no mode 'task' (it has: none yet)`. The fake entry adds a test-only `model` mode, one scripted model call, so the hub tests run real processes.
  - **Results**: `Hub.run(payload, cwd=, log=)` returns the text or a `WorkerFailure`, the same as `_run_one_task_async`. A worker that exits without a result gives `ERROR worker process <pid> exited with code N before its result; see <worker.log>`. A worker that cannot take its payload up still connects and sends its failure (`ERROR the worker process could not start: …`). A cancelled `Hub.run` stops its worker before it re-raises.
  - **Hub loss**: until S7 adds `SUBAGENT_RECONNECT_WAIT`, a worker whose hub goes away cancels its mode at once and exits 3.
  - **Stale socket**: a hub killed with SIGKILL leaves its socket file; the next hub on that path unlinks it before it binds.

**S4. Process-backed depth-1 workers, no windows yet.** Needs S1 and S3.
- Files: `worker_main.RemoteParent`; hub handlers (`started`, `status`, `record`, `usage` with the single-writer charge rule, `boundary`, `last_read`, `waited_on`/`unread`/`notes`, `lend`/`take_back`, `hook`, `ended`, `observing`/`observed`; `result` is S3's); `task_jobs.Worker`: a `paused` setter that notifies, `RemoteContext`; `js/repl.py`: install `SubagentAssembly(worker=hub.run_worker)` on `STOCK_CONTEXT` when the new `SUBAGENT_PROCESS` is on (register it in `js/settings.py` and `defaults/settings.json`, default off); `observer.py`: hub-side count API. Until S6, a process worker's registry drops fan-out (`_without_fan_out`).
- Tests: new `tests/test_worker_process.py`, REPL driver plus fake entry:
  - a background run delivers its result note and, with SUBAGENT_WAKE, a wake turn;
  - list and poll texts equal the in-process run of the same script;
  - send to a running worker arrives at its next boundary;
  - send to a finished worker starts a new process on the same chat;
  - kill returns `STOPPED` and the pid is gone within `KILL_GRACE_S`;
  - pause shows `paused` in poll and lends the slot (a queued sibling starts with `SUBAGENT_WORKERS_MAX=1`);
  - `usage.totals(main session)` equals the in-process run;
  - a worker that dies mid-turn returns `ERROR … worker process exited …; see <worker.log>`.
  - **Parity test**: with `REQUEST_LOG` on, the worker's first request dump in `debug.log` (system, tools, messages) is byte-identical across modes, for a fresh chat and for a `session_id` resume.

**S5. Windows over the wire.** Needs S4; parallel with S6.
- Files: new `js/screen_ops.py` (worker adapters that serialize, a merging 50 ms flusher, the hub applier, the `screen-ops.jsonl` writer for committed ops); `js/subagent_windows.py` remote mode (`RemoteWindow` link, `finished` without an in-process chat, `set_model_config` via `set_route`, `start_compact` via a compact process, `send` via a turn process); `js/repl.py` sends `size` on resize and `shown` on window switch; the status bar reads `RemoteContext`.
- Tests:
  - golden test: the same scripted subagent turn gives identical `Scrollback.text()` in both modes;
  - a hidden window receives no `answer_update` ops;
  - the status bar in a process window shows the worker's model and phase;
  - the core cases of `tests/test_subagent_windows.py`, `test_window_lifecycle.py`, `test_window_model.py` and `test_window_compaction.py`, run in process mode through a fixture parameter.

**S6. Nested workers.** Needs S4; parallel with S5.
- Files: a worker-side `task` tool handler that sends `task` RPCs carrying a caller snapshot (owner, depth, handle, cfg wire, seat, result-share settings); a hub-side `CallerProxy` `ToolContext` with the worker's `Slot` in `SLOT`, its seat for `_until_done_or_told`, and `_running_in` set to its window; `notice` forwarding of children's start and end lines; `charge` forwarding; drop S4's `_without_fan_out`.
- Tests:
  - depth cap, SUBAGENT_TREE_MAX refusal and place-note texts equal in-process;
  - killing a depth-1 worker ends its depth-2 pids;
  - pause covers the subtree;
  - a depth-2 `ask` cuts its depth-1 parent's foreground wait short with the `_TOLD` reply;
  - the depth-1 chat's usage records include depth-2 calls and are all written by one pid.

**S7. Lifecycle and jail.** Needs S4; parallel with S5 and S6.
- Files: `repl.py` exit path (parallel cancel, one grace, kill); `worker_main` hub-loss handling (`SUBAGENT_RECONNECT_WAIT`, used only to stop in this step); `jail_add` forwarding.
- Tests:
  - REPL driver exit with three running workers returns within `KILL_GRACE_S + 2` s with no worker pid left;
  - a hub run in a child process and SIGKILLed: its worker exits within the wait, its chat is saved, `task_records.adopt` lists it interrupted, and `task resume interrupted` restarts it;
  - under `-C`, a worker's shell reads a `/tmp` file written by the main agent's shell, and no per-worker bwrap self-test runs.

**S8. Turn it on.** Needs S5, S6 and S7.
- Change: `SUBAGENT_PROCESS` defaults to on. Update `docs/subagents.md`, the one-loop statements in `docs/technical-guide.md`, and the skills `js-runtime-loop` and `js-repl-screen` ("that loop also runs … every subagent").
- Done: the S0 benchmark on yoda shows p95 echo latency with 16 workers at or near the N=0 baseline; `just test` is green.

**S9. Reload.** Needs S8. Three sub-steps, in order.
- **9a.** Worker reconnect loop, held results, re-sent pending RPCs with ids, hub adoption from `hello`s. Test: a `Hub` object is torn down and recreated in-process; real workers reconnect, the tree keeps its handles, a result produced in the gap is delivered.
- **9b.** `hub-state.json` write and read, and window rebuild from `screen-ops.jsonl`. Test: `Repl` torn down and restarted in-process from the state file; window `Scrollback.text()` equals the text before; a queued worker is spawned by the new hub.
- **9c.** `/reload` command (a `Command` row with `turn_state=True` and a `CMD_RELOAD` Message) doing `execv` with the state file. Test: one pty test (drive_repl_pty) where a worker streaming at reload keeps streaming into its window afterwards and its result wakes the main agent.

Order: S0 runs alongside everything. S1 ∥ S2, then S3, then S4. After S4, S5 ∥ S6 ∥ S7, then S8, then S9.

---

## 4. Risks and how the plan notices each

1. **Config or process-global state not shipped**, so a child runs with a different model, a missing `/set` or a missing live setting (`_settings.live_value` readers such as TOOL_ARGUMENT_STRICT). Noticed by the S2 codec test and the S4 request-bytes parity test.
2. **Prompt-cache drift on fresh workers** (tool order, env block, place note). Noticed by the S4 parity test. Resumed chats are already protected by `kept_system_prompt`.
3. **Usage double-counted or missing, or two writers on one `session.jsonl`.** Noticed by the S4 and S6 totals and single-pid tests.
4. **The lag only partly goes away**: rendering visible windows and the main agent stay in the REPL (the 45-sample profile puts about half its samples in prompt_toolkit). Noticed by the S0 benchmark before and after. Already damped by hidden-window suppression, 50 ms op batches and SCREEN_REDRAWS_MAX.
5. **Start latency and memory**: about 0.6 s of imports and roughly 90–130 MB per worker; 19 workers ≈ 2.5 GB (*inferred* from the measurements above). A forkserver can come later if S0 shows start time hurts.
6. **Orphan workers spending money after a REPL crash.** Bounded by `SUBAGENT_RECONNECT_WAIT`; tested in S7.
7. **Jail differences**: a separate `/tmp` (fixed by `jail.adopt`) and `/add` binds made after a worker starts (`jail_add`). S2 and S7 tests.
8. **Protocol drift across a reload**: old workers keep talking the old version. Mitigation: a version in `hello`, additive changes only, the hub accepts N-1. Add a 9a test with a stub that speaks the older version.
9. **Race between `send` and a worker's last read.** Prevented by running the last read in the hub (`last_read`); an S4 test sends exactly at the end.
10. **Process-mode tests are slower and timing-sensitive.** Keep in-process tests as the main suite, bound every process test with `within(...)`, and never use bare sleeps.
11. **Idle processes**: a worker waiting on its children keeps its process (its slot is lent). The count is bounded by SUBAGENT_TREE_MAX.

## 5. Questions for the owner, each with a recommendation
- **Q1. REPL exit with workers running: stop them (today's behaviour) or detach them?** Stopping saves their sessions and lists them as interrupted on the next resume. Detaching would let them keep running headless, with the next resume re-adopting them through the S9 machinery. *Recommend stop by default*; detach costs little once S9 exists, but unwatched spending is your call.
- **Q2. `-p` and ACP: keep their subagents in-process, or move them to processes too?** *Recommend in-process*: there is no screen to lag. Revisit after S8.
- **Q3. Keep `SUBAGENT_PROCESS off` as a lasting fallback, or drop the REPL's in-process branch after S8?** *Recommend dropping the REPL branch* once the S0 numbers hold; `-p` keeps the in-process code anyway.
- **Q4. When the REPL vanishes: wait 60 s and then stop as interrupted, or finish headless and leave the result on disk?** *Recommend wait, then stop.*
- **Q5. After `/reload`, running workers keep the old code until they end. Acceptable?** *Recommend yes.*
- **Q6. After a reload, should a subagent window replay its full op log (bounded by SCROLLBACK_LINES_MAX), or only the last exchanges as the main window does?** *Recommend full replay.*
- **Q7. Should live `/set` and `/fset` changes reach running workers?** Today a running subagent keeps its per-turn settings but sees display and fset changes at once. *Recommend forwarding display and fset changes only*, which matches today.

**Noticed**:
- On every assistant reply, `registry.dispatch_registry` → `mcp/host.py:350 control_tools` → `toolkit/descriptions.py:101 load_description` → `paths.find` does filesystem `stat`s on the event loop. It shows in `/tmp/ape-lag.txt` (5 of 45 samples) and stays on the REPL loop for the main agent after this change. Caching the descriptions is a separate, cheap fix.
- `js-repl-screen` SKILL.md and `docs/subagents.md` say every subagent runs on the REPL's loop; S8 must update them.
