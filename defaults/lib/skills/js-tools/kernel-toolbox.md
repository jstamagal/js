# kernel and toolbox

Code: `js/toolkit/kernel.py` (the tool, its cells and handles, the calls cells make to js's tools), `kernel_process.py` (the program it starts: IPython, the pictures, the `tools` object, and the guard that ends it all; standard library and IPython only, so it works in the jail), `toolbox.py`, `toolbox_source.py` (what the toolbox runs inside the kernel: `export` and `load`). Contracts: `defaults/etc/tool_descriptions/kernel.md`, `toolbox.md`. Tests: `tests/test_kernel.py`, `tests/test_toolbox.py`.

An agent has them when its `agent.yaml` lists `kernel:eager` and `toolbox:eager` (or `:lazy`). `kernel` is left off the surface when IPython (the `kernel` extra) is missing. `toolbox` stays, and can still `save` with an explicit `source`.

## kernel

### The process

- IPython in a process of its own, on **the interpreter that runs js**. To add a package: `uv pip install --python <sys.executable> pkg`. `just sync` keeps it; the release of the next `just install` has a venv without it. Under `-C` it is read-only. A project's venv is reached with `!.venv/bin/python …`.
- **One kernel per ToolContext**: one a session, and one for each subagent, ended when its turn ends. It starts with the first cell, about 0.1 s.
- It gets js's environment. Under `-C` it runs in the jail with the environment a `shell` command gets there (`PARANOID_MODE`, `SHELL_ENV_KEEP`, `JAIL_ENV`), and when one of those, `JAIL_BIND` or `JAIL_HIDE` changes, the next call starts a new kernel and says that everything defined is gone.
- js holds one end of a socket pair. When js closes it or dies in any way, the kernel's parent process kills the kernel. At the end js also kills what the cells left in the kernel's process group; what was started with `nohup` or `setsid` stays, under `-C` until js ends.

### Parameters

`code`, `action` (`run|poll|wait|interrupt`, default `run`), `handle`, `timeout` and `restart`.

- `run` waits `timeout`, else `PYTHON_KERNEL_WAIT` (**5 s**). A cell still running then goes on:
  ```
  cell 4 is still running after 5.0s
  …partial output…
  HANDLE 4 RUNNING
  ```
- `poll` returns what it printed since the last result, `wait` blocks up to `timeout` (120 s) for its end, then interrupts it. A message for the agent ends the wait of `run` and `wait` early and leaves the cell running.
- `interrupt`, like ^C or Esc on the turn, is one SIGINT to the cell and the programs it runs. The namespace stays.
- `restart=true` ends the kernel. For a cell that catches the interrupt.
- New `code` while a cell runs is refused: `ERROR: cell 4 is still running (…): poll it, wait for it or interrupt it first`.

### What a result holds

- What the cell printed, its last value, the traceback. `!cmd` prints as it goes and ends in `[exit N]` when it failed.
- `IMAGE <path>` where a picture was shown: a matplotlib figure, a PIL image, `display(Image(…))`, the bytes of an image file, or an image `tools.read` returned. The file is in the chat's `tool-results/`. With vision the picture itself is in the result, once a cell, at most 20 a result; without, a line says that the model gets none.
- `DEFINED <names>` (a function or class with its signature), `GONE <names>`, and `NAMESPACE <names>`: every function and class defined in the kernel, as the kernel lists them after each cell. Empty `code` returns just `NAMESPACE`.
- Above `TOOL_RESULT_MAX` the printed output is cut to its head and tail, with the path of the file that holds all of it.
- What a thread or a program left behind prints later opens the next cell's result.

### Async

Cells run on a live event loop: use top-level `await`; `asyncio.run(...)` raises. Blocking on the kernel's own loop (`run_coroutine_threadsafe(...).result()`) hangs; `interrupt` clears it.

### Death

`ERROR: the kernel died (killed by SIGSEGV) in cell N. …` comes with the cell it died in. One that died between calls is replaced by the next call, whose result says so.

## `tools` inside cells

- `tools.<name>(...)` calls a js tool and returns its **whole, uncapped** text. Keyword arguments are the tool's parameters; positional ones fill them in schema order. Use the js names (`tools.names()` lists them), never the prefixed schema names; `tools.call("name", ...)` takes any name.
- A refusal or failure raises `tools.ToolError` with the `ERROR` text.
- There are the tools on the agent's surface, but `kernel` and `toolbox` (they need the kernel idle), `task`, and what runs on js's event loop: `ask`, MCP tools and `tool_discovery`.
- A call is checked like a direct one: the schema, the tools.yaml bans, the `on tool_call` handlers, the approval and path confinement. A cell's `read` counts as the model's: a later `write` or `edit` is refused only when the file changed after it.
- Calls run one at a time. Interrupting a cell stops the tool it waits for. Relative paths start from js's working directory, not the kernel's `os.getcwd()`.

```python
hits = tools.fs_search(pattern="def ", path="js/toolkit", output_mode="count")
big = [l for l in hits.splitlines() if l and int(l.rsplit(":", 1)[1]) > 40]
print("\n".join(big))
```

## toolbox

**Schema.** `action` (required: `list|save|load|history|restore`), `name`, `note`, `scope` (`local|global`), `revision` and `source`.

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
→ saved count_acme_words r1 [shelf] <home>/bin/.shelves/<project-path-hash>/count_acme_words.py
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
