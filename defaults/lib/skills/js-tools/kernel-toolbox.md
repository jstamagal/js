# toolbox

Code: `js/toolkit/toolbox.py`. Contract: `defaults/etc/tool_descriptions/toolbox.md`. Tests: `tests/test_toolbox.py`.

**Schema.** `action` (required: `list|save|load|history|restore`), `name`, `note`, `scope` (`local|global`), `revision` and `source`.

**Saved tools are not model tools.** A saved tool may call `tools.*` and other saved tools.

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

**What save refuses**
- Any name that is still free and is not a builtin, `tools` or another saved tool. Nothing is written (`TOOLBOX_REQUIRE_BOUND_NAMES` on):
  `ERROR: 'top_words' uses LIMIT, which the file would not carry: a later session that loads it would NameError. Save them as their own tools, inline them into this definition, or pass the whole definition in \`source\`.`
  Fix it by taking the value as a parameter, building it inside the function, or saving the helper first.
- A name that is not an identifier, a body that does not parse, a body with no top-level `def` or `class` of that name.

**Secrets.** Read them at call time, `os.environ["X"]`, so the file carries only the variable's name.

### load, list and history

- `load`:
  - Execs every file, one try/except each, and re-runs `NameError` failures after the rest, so sibling tools resolve.
  - Reports `TOOLBOX loaded <name> rN [label] <authors>, …`, then `TOOLBOX BROKEN <name>: <reason>` for each failure, then `NAMESPACE …`.
- `list` prints `name rN [label] model -> model`. A broken file is marked `BROKEN: …`.
- `history name=X` prints each revision's date, model and note, plus `restorable: r1, r2`.
- `restore name=X revision=N` writes revision N back as a new revision.
- Both take the copy this project loads; `scope=global` (or `local`) takes the copy in that scope when the name exists in both.

**Seeding.** With `TOOLBOX_SEED_EXAMPLES` on (the default), the first `list` or `load` copies `js/toolkit/toolbox_examples/word_frequencies.py` to `<home>/bin/` once. `<home>/bin/.seeded` records that it had its turn, so a deleted example stays deleted.
