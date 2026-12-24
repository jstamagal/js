# js × irciipy — non-blocking, event-first, windowed

Design notes. Branch `nonblocking-windows`. The async REPL (step 1) is the
only REPL. Later steps are still design.

## North star

- js NEVER blocks the REPL. Typing always works.
- A turn and its subagents are background tasks. Cancel any, anytime (ESC).
- Every piece of js output is a **structured event**. irciipy formats it.
- Windows = ircII model: many windows, ONE full-screen at a time, switch /
  swap / kill / hide / resize, bind a window to a key. Hidden windows keep
  running.

## Three load-bearing pieces

### 1. Agent identity: `model!provider@baseurl`

Every running agent/subagent gets an IRC-style identity (`nick!user@host`):

    opus-4-8!anthropic@api.anthropic.com

- nick = model, user = provider, host = baseurl.
- This string is the `source` on every event that agent emits.
- Windows bind to a source glob. irciipy already globs (`*` `%`):
  `/window bind opus*!anthropic@*`.
- Subagent N is just another identity → its own window, addressable.

### 2. The event schema (all output is an event)

Nothing in the turn path writes to stdout. It emits an `OutputEvent`:

    name    one of the canonical set (stream, tool_call, tool_result,
            response, reasoning, notice, error, subagent, set_row, ...)
    source  the model!provider@baseurl that produced it
    args[]  ordered positional values  -> irciipy $0 $1 $2 ...
    fields{} named values (rich hooks, structured logs)
    text?   optional default rendering (fallback when no hook fires)

(`js/output.py` has the name and the fields; source, args and text wait for
the hooks that read them.)

- js ships a DEFAULT irciipy script that formats each event. **No hardcoded
  English in the hot path.**
- Example — `/set` list does NOT print rows. It emits `set_row` events with
  `args=[key, value]`. Default hook:

      on set_row * {echo $G $0 = $1}

  You rewrite the format string, not js.

### 3. Non-blocking runtime

Full async, not worker threads (fork B resolved — see below).

- The REPL owns the ONE event loop. A prompt_toolkit `Application`
  (`js/screen.py`) keeps input live; turns and subagents are `asyncio.Task`s
  on that loop, tracked by `js/supervisor.py`.
- `model_client.stream_model_async` / `runtime.run_turn_async` are the real
  primitives; the sync `stream_model` is a thin wrapper kept for callers off
  the loop.
- Tools are sync (subprocess/file IO) → each turn's tool dispatch runs in
  `run_in_executor`, so the loop stays free while tools execute.
- Subagents schedule onto the SAME loop from the tool-dispatch thread via
  `run_coroutine_threadsafe`, as cancelable `subagent` jobs — not a private
  loop (that would leave them detached and un-cancelable).
- `js/screen.py` splits the terminal into scrollback, a one-line status bar,
  and the input line. The scrollback region is a set of windows
  (`screen.Windows`): the main conversation starts in slot 1 and each subagent
  launched from the REPL gets its own (`js/subagent_windows.py`, user guide
  "Windows").
- Cancel = `task.cancel()`. ESC cancels the running batch of tool calls and the
  turn goes on; Ctrl-C, or ESC again, cancels the active turn, whose
  `CancelledError` handler persists partial work and heals orphaned tool_calls.
  A cancelled batch skips its queued tool calls, ends what a running call is
  blocked on (`ToolContext.stoppable`: a command, a kernel cell, a search, an
  HTTP request), and waits for that call to return
  (`turn_dispatch.dispatch_batch`).

## Windows (the view)

- A window = a scrollback buffer + a binding (which sources/events it shows).
- Screen shows ONE window full-size (or a split when asked). Others live
  hidden.
- `/window` is ircII's op chain (`js/repl_window_commands.py`, user guide
  "Windows"): new, kill, hide, show, swap, refnum, next, back, name, number,
  move, grow, shrink, size, balance. Binding a window to sources is not built.
- Low-vision default: one big window. Splits are opt-in, never forced.

## irciipy → library

Today it is a near-complete REPL. Turn it into an embeddable lib:

- Public API: `feed_event(OutputEvent) -> rendered lines (+ target window)`.
- Expose: symbol table, hook registry, expand/format, command dispatch.
- js owns the loop + windows; irciipy owns formatting + scripting + hooks.
- The seam already exists: `js/events.py EventHooks.set_dispatcher(...)`.
  irciipy becomes that dispatcher.

## Build order (step 1 shipped)

0. **Event schema + OutputSink** — DONE. `js/output.py`: `OutputEvent`, `Sink`.
1. **Async runtime + supervisor** — DONE. `stream_model_async` /
   `run_turn_async` primitives; `js/supervisor.py` job registry; the async
   REPL (`Repl.run`/`Turns.advance`/`Turns.run_turn` in `js/repl.py`) on the
   `js/screen.py` Application; subagent fan-out on the shared loop as
   cancelable jobs.
   (Supersedes the old worker-thread plan.)
2. **Wire output through events.** — DONE for the turn loop (js-2lg.1):
   `run_turn_async` emits `OutputEvent`s to `Telemetry.sink`; the default sink
   is `js/console.py`'s `ConsoleSink`, byte-for-byte what js printed. The
   status bar reads the turn's state from `TurnStatus` on the `ToolContext`
   instead of parsing stdout.
3. irciipy as dispatcher: events → ON hooks → rendered text.
4. `/window` commands + key bindings — DONE for subagent windows: Ctrl-W N,
   `/window [N | kill [N]]`, `[Act: ...]` on the bar. Binding a window to a
   source glob is step 5.
5. `model!provider@baseurl` identity on every event; window↔source binding.
6. Fire-and-forget subagents into windows. (The stop flag checked between
   tools on cancel is done: `turn_dispatch.DispatchProgress`.)

## Open forks

- **A. Topology (open).** irciipy in-process (one binary) vs out-of-process
  daemon + view (your `ircii-go/bitchtea` shape). Assumed default: in-process
  first, daemon later — the event stream is the wire protocol either way.
- **B. Concurrency (RESOLVED → full async).** Worker threads were the fallback;
  we went full async instead. Reversible if it disappoints.
