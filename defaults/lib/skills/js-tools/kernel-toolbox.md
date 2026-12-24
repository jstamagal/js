# kernel and toolbox

Code: `js/toolkit/python_kernel.py` (the session, cells, handles, compose), `python_kernel_bridge.py` (the `tools` socket server), `python_kernel_client.py` (what js runs inside the kernel: the `tools` client, and the namespace listing, `export` and `load` js asks for; standard library only, so it works in the jail), `js/toolkit/toolbox.py`, `js/kernel_display.py` (terminal render only). Contracts: `defaults/etc/tool_descriptions/kernel.md`, `toolbox.md`. Tests: `tests/test_kernel_toolbox.py`, `tests/test_kernel_tools_bridge.py`.

**Neither tool is on the stock `defaultagent`.** Add `kernel:eager` and `toolbox:eager` (or `:lazy`) to `agent.yaml`. The `js init` scaffold already lists them. `kernel` is removed from the surface when `jupyter_client`/`ipykernel` are missing. `toolbox` stays, and can still `save` with an explicit `source`.

## kernel

### The process

- A real ipykernel started through `jupyter_client` over unix sockets in a private 0700 temporary directory. It runs **the interpreter that runs js**.
- To add a package: `uv pip install --python <that sys.executable> pkg`. It is gone after the next `just sync`.
- **One kernel per ToolContext**, which in practice means one per session. Each subagent gets its own kernel, shut down when its turn ends.
- The kernel starts lazily on the first call. That result opens `kernel started (cwd …); the namespace is empty`.
- Artifacts go under `<chat>/kernel/<stamp>-<hex>/`: figures, plus `kernel.log` holding the kernel's own stdout/stderr. The fallback is `<home>/tmp/kernel/`.
- The kernel gets all of js's environment. Under `-C` it runs inside the jail with all of it too when `PARANOID_MODE` is off, only `SHELL_ENV_KEEP` when it is on, and `JAIL_ENV` on top only when it is off. If the jail settings or `PARANOID_MODE` change, the jailed kernel is replaced and its state is lost.

### Parameters

`code`, `action` (`run|poll|wait|interrupt`, default `run`), `handle`, `timeout` (default 120), `restart` and `verbosity` (`quiet|normal|verbose`). `verbosity` changes only the operator's terminal render; the model gets the same text either way.

### Timing: the most common surprise

- `run` waits `min(PYTHON_KERNEL_WAIT, timeout)`. `PYTHON_KERNEL_WAIT` defaults to **5 s**. A cell still running then is **not** stopped; it comes back as:
  ```
  cell 4 is still running after 5.0s (handle 4). Poll it with action="poll", handle="4"; interrupt it with action="interrupt".
  …partial output…
  HANDLE 4 RUNNING
  ```
- `poll` returns unread output, including output from a completed handle, plus `cell N finished (3.0s).` or `still running`.
- `wait` blocks up to `timeout`. **If that runs out it interrupts the cell**, and the result says `INTERRUPTED after Ns … the namespace and everything defined in it are intact.`
- A message for the agent ends the wait of `run` and `wait` early, says so, and leaves the cell running.
- `interrupt` sends SIGINT, re-sends it every second for up to 10 s, and keeps the namespace.
- `restart=true` destroys the namespace. Use it only for a dead kernel, or a cell blocked in a syscall that ignores SIGINT.
- New `code` while a cell runs is refused: `ERROR: the previous cell is still running (…); interrupt it or wait`.

### Output lines

A finished cell ends with:
- `DEFINED <names>`: every new visible name, including imports and plain values. Callables carry their signature.
- `GONE <names>`: names that were deleted.
- `NAMESPACE <names>`: functions and classes defined in `__main__`, read from the live kernel on every call: the listing travels in the cell's own reply (a `user_expressions` entry), and is asked for separately only after a cell that raised. This is the record of what the session has built.

A running cell ends `HANDLE <id> RUNNING`. Empty `code` returns just `NAMESPACE`.

**Figures** (png/jpeg/gif/webp) are saved as `cellNNNN-NN.ext` and reported as `IMAGE <path>`.

**Caps.** A result larger than `TOOL_RESULT_INLINE_MAX` spills like other tool results. Above `TOOL_RESULT_MAX`, the *middle* of the printed output is cut (`[N bytes of output not shown]`), and the traceback, the `IMAGE` lines and the footer are always kept.

### Async

Cells run on a live event loop, so use top-level `await`. `asyncio.run(...)` and `run_until_complete` raise "already running". Blocking on the kernel's own loop (`run_coroutine_threadsafe(...).result()`, or a sync wrapper around an async client) hangs; `interrupt` clears it. Build async clients inside the function and `await client.aclose()` in a `finally`.

### Death

- **Mid-cell:** `ERROR: the kernel died during execution (cell N). Everything defined in this session is gone; call again with restart=true and rebuild.`
- **Between calls:** the next call starts a fresh kernel, and its result says `the previous kernel died, so everything defined before is gone`.

## The `tools` bridge inside cells

- `tools.<name>(...)` calls a js tool and returns its **whole, uncapped** text as a Python value.
  - Keyword arguments are the tool's parameters. Positional arguments fill parameters in schema order.
  - Use the **short js names** (`tools.read`, `tools.fs_search`), never the prefixed schema names.
- `tools.call("name", ...)` does the same for a name that is not a Python identifier.
- `tools.names()` lists the callable tools.
- A refusal or failure raises `tools.ToolError` carrying the `ERROR` text.

**What can be reached.** Only tools on the agent's surface. These are refused:
- `kernel` and `toolbox` (they would run in the busy kernel)
- `task` ("runs subagent turns; call it directly")
- coroutine handlers such as MCP tools and `tool_discovery`

**Every call is checked like a direct call, in this order:**
1. the schema
2. tools.yaml bans
3. `on tool_call` hooks, which can refuse or rewrite the call
4. path confinement and the read-before-write gate

A cell's `read` therefore counts for a later `patch`.

**Behaviour**
- Calls are served one at a time.
- Interrupting a cell does not stop a tool call it is waiting on.
- Relative paths resolve against js's working directory, not the kernel's `os.getcwd()`. Pass absolute paths after an `os.chdir`.

**Example cell:**
```python
hits = tools.fs_search(pattern="def ", path="js/toolkit", output_mode="count")
big = [l for l in hits.splitlines() if l and int(l.rsplit(":", 1)[1]) > 40]
print("\n".join(big))
```

## toolbox

**Schema.** `action` (required: `list|save|load|history|restore`), `name`, `note`, `scope` (`local|global`), `revision`, `source` and `verbosity`.

**Saved tools are not model tools.** `load` execs the files into the kernel namespace. After that, you call them **inside `kernel` cells**. Nothing saved is callable until `toolbox action=load` has run in that session. A saved tool may call `tools.*` and other saved tools.

### Where files live

| Layer | Path | Label |
|---|---|---|
| global | `<home>/bin/<name>.py` | `[global]` |
| shelf (the default for a project) | `<home>/bin/.shelves/<project-path-hash>/<name>.py` | `[shelf]` |
| project | `<dir>/.js/bin/<name>.py`, **only if that `.js/bin/` already exists** | `[project]` |

**The project shelf**
- The shelf directory is keyed by the SHA-256 of the canonical project path.
- Legacy slug directories remain on disk. Move a legacy shelf, including its `.history/`, only after confirming which project owns it.
- The project is the nearest `.git` root, or the start directory outside a repository.
- A linked git worktree uses its main repository's shelf.
- When the project is `$HOME`, the shelf is `<home>/bin/` itself.

**Read order.** Global, then this project's shelf, then each project `.js/bin` from the root down. The nearer layer wins a name clash. Another project's shelf is never read.

**Where a save goes**
- No `scope`, a name already known: the new revision goes into the layer the tool already lives in.
- No `scope`, a new name, or `scope=local`: the nearest existing `.js/bin/`, else the shelf. A local copy of a global name shadows the global one.
- `scope=global`: `<home>/bin/`. A global tool may only call other global tools. Under `.isolate` there is no global toolbox, and this is refused (`… is isolated from the home, so it has no global toolbox …`).
- To keep a project's tools inside the repository, create `<repo>/.js/bin/` once. Later saves of new names land there.

### Files, revisions and history

- Line 1 of each file is a header: `# js-toolbox: {"history":[{"date","model","note","revision"},…],"name":…,"revision":N}`. A blank line and the body follow.
- Each save first archives the previous file to `<dir>/.history/<name>.r<N>.py`, which is never overwritten, then writes the next revision.
- Each layer numbers its revisions on its own.
- `restore` writes an old body as a **new** revision with the note `rolled back to rK`, so nothing is lost.

### save

**Without `source`**, save reads the definition out of the live kernel: `inspect.getsource`, IPython's `In` history, or the class recorder.
- Free names that the kernel binds to modules, or to importable classes and functions, are **hoisted** into the file as import lines, keeping `from X import Y as Z` aliases. The result reports `hoisted into the file: …`.

**What save refuses**
- Any name that is still free and is not a builtin, `tools` or another saved tool. Nothing is written (`TOOLBOX_REQUIRE_BOUND_NAMES` on):
  `ERROR: 'top_words' uses LIMIT, which the file would not carry: a later session that loads it would NameError. Save them as their own tools, inline them into this definition, or pass the whole definition in \`source\`.`
  Fix it by taking the value as a parameter, building it inside the function, or saving the helper first.
- A name that is not an identifier, a body that does not parse, a body with no top-level `def` or `class` of that name, or a live object whose source could not be recovered. Pass explicit `source` for a replacement defined under a different name.

**Secrets.** Read them at call time, `os.environ["X"]`, so the file carries only the variable's name.

### load, list and history

- `load`:
  - Execs every file, one try/except each, and re-runs `NameError` failures after the rest, so sibling tools resolve.
  - Reports `TOOLBOX loaded <name> rN [label] <authors>, …`, then `TOOLBOX BROKEN <name>: <reason>` for each failure, then `NAMESPACE …`.
  - `load` and `save` without explicit `source` need an idle kernel.
- `list` prints `name rN [label] model -> model`. A broken file is marked `BROKEN: …`.
- `history name=X` prints each revision's date, model and note, plus `restorable: r1, r2`.
- `restore name=X revision=N` writes revision N back as a new revision.
- Both take the copy this project loads; `scope=global` (or `local`) takes the copy in that scope when the name exists in both.

**Seeding.** With `TOOLBOX_SEED_EXAMPLES` on (the default), the first `list` or `load` copies `js/toolkit/toolbox_examples/word_frequencies.py` to `<home>/bin/` once. `<home>/bin/.seeded` records that it had its turn, so a deleted example stays deleted.

### A full cycle (real output, abridged)

```text
kernel  code="import re\nfrom collections import Counter as C\ndef count_acme_words(text, limit=3):\n    return C(re.findall(r'\\w+', text.lower())).most_common(limit)"
→ DEFINED C, count_acme_words(text, limit=3), re
  NAMESPACE count_acme_words
toolbox action=save name=count_acme_words note="first cut: regex word count"
→ saved count_acme_words r1 [shelf] <home>/bin/-tmp-proj/count_acme_words.py
  authors: <the session's model>
  hoisted into the file: from collections import Counter as C; import re

# next session
toolbox action=load
→ TOOLBOX loaded count_acme_words r1 [shelf] …, word_frequencies r1 [global] js
  NAMESPACE count_acme_words, word_frequencies
kernel  code="print(count_acme_words('Beta beta GAMMA', limit=2))"
→ [('beta', 2), ('gamma', 1)]

# refine, inspect, roll back
kernel  code="import re\nfrom collections import Counter as C\ndef count_acme_words(text, limit=3):\n    return C(re.findall(r'[a-z]+', text.lower())).most_common(limit)"
toolbox action=save name=count_acme_words note="ignore digits"     → refined count_acme_words r2 [shelf] …
toolbox action=history name=count_acme_words                       → r1 …: first cut… / r2 …: ignore digits / restorable: r1
toolbox action=restore name=count_acme_words revision=1            → refined count_acme_words r3 [shelf] …
```
