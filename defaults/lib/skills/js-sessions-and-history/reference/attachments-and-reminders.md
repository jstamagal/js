# Attachments, pastes, images, reminders, "memory", and messages.py

Code: `js/attach.py` (`@path`, `-f`, message building), `js/pastes.py`,
`js/clipimage.py`, `js/imagefit.py`, `js/media.py`, `js/snippets.py` +
`defaults/etc/snippets/*.md` (reminder text), `js/hookexec.py`, `js/memory.py`
(the session journal), `js/messages.py` (operator-facing strings).

## Exact spellings

| looks like | real spelling |
|---|---|
| `<system-reminder>` | js never emits it. js's tag is **`<js-reminder>`** |
| `[Paste #1]` | `[paste #N +X lines]` (over the line limit) or `[paste #N X chars]` |
| `[Image #1]` | `[image #N]` (no leading zero) |
| `<included-file name=…>` | `Attached file: /abs/path (N bytes)` + a fenced block |

## `@path` in a user message

Runs on every REPL line and steered line (`attach.split_repl_attachments`). A
`-p` prompt is never read for `@`, typed, piped or `"$(cat x)"`: js cannot tell
those apart, so `-f` is how a `-p` run attaches.

- `@"my file.png"`, `"@my file.png"` and `@my\ file.png` name a path with
  spaces. Any other quote in the line, an apostrophe among them, is prose.
- A word is an attachment when it **starts** with `@` and the rest names a
  file or directory that exists, relative to the cwd. Prose punctuation after
  the name (`@notes.md,`) stays in the text. Anything else stays text as typed
  (`@all`, `@pytest.mark.parametrize(`, a mistyped path); one with a path's
  shape gets an `ATTACHMENT_LEFT_AS_TEXT` warning.
- The token is cut out of the prompt; duplicates collapse. **No globbing**:
  `@*.py` is a literal path, not found.

What each target becomes (blocks joined with `\n\n`, prompt first):

| target | becomes |
|---|---|
| text file | `Attached file: /abs/path (N bytes)[ [truncated to K bytes]]` + a fence lengthened until it does not occur in the text |
| directory | `[User referred to directory /abs/path]`; nothing inlined |
| image (by magic bytes) | `VISUAL_FILE /abs/path mime=<m> size=<n> bytes` + the bytes as `media` (vision on), or `… (vision disabled; image bytes not sent)` |
| binary | `ATTACHED_BINARY_FILE <path> type=<mime> size=<n> bytes (content not inlined)` |
| text over `ATTACHMENT_INLINE_MAX` (REPL `@path`, steered line, ACP) | path and size, with guidance to read the relevant portions through file tools or ask for an excerpt. A one-shot `-f` file or stdin is never referenced |
| missing | `-f`: exit 2. REPL `@word`: stays in the text; a warning when it had a path's shape |
| fifo etc. | error `ATTACHMENT_NOT_A_FILE` |

All text attachments of one message share the attachment room (see
`compaction-and-context.md`): what the request has left after the chat. A file
that fits goes whole; one that does not is cut to the room at a UTF-8 boundary
with an `ATTACHMENT_TRUNCATED` warning that gives the file's size, what was
kept, the tokens it needed and the tokens left. That holds in every mode: `-f`,
stdin, REPL `@path`, steered lines, an ACP steer. Images use the vision path and
take their tokens from the room, uncut.

**There is no reliable escape for a literal `@`.** `\@x` and `'@x'` still
attach a file `x` that exists (the shell-word parse removes the quoting). Keep
`@` from starting the word (`(@x)`, `me@x.com`). Mentioning a directory with
`@dir` is harmless: it becomes the one `[User referred to directory …]` line.

Text pasted into the REPL is expanded before the attachment split, so a pasted
`@some/path` token is treated as an attachment too.

## `-f` / `--file PATH`

- Repeatable; `-f -` attaches stdin bytes as `<stdin>` (needs piped stdin; cannot
  combine with `-p -` or with no `-p`).
- Any `-f` makes the run headless. With no `-p`, the files **are** the prompt
  (plus piped stdin text, if any).
- The `-p` text comes first, then the `-f` files in order, all in one user message.
- Refused with `--compact`: `-f/--file works only with a prompt or a
  pipe. Use @path in the REPL.` In the REPL use `@path`.

```bash
js -p "summarize the differences" -f a.md -f b.md
js -f notes.txt                         # the file is the prompt
cat log.txt | js -p "what failed?"      # piped text joins the prompt
```

## Pastes

- A bracketed paste becomes one part of the line, drawn as its label, when it has more than
  `PASTE_COLLAPSE_LINES` (10) lines or more than `PASTE_COLLAPSE_CHARS` (1000)
  characters (0 = no limit), in the main input buffer only.
- Stored **in process memory only**, numbered for the life of the process.
- Put back on submit, before attachments and the turn; text that reads like a
  label is only text. `session.jsonl` and prompt history
  hold the full text, never the label.

## Images

**Clipboard** (`PASTE_IMAGE_KEY`, default `c-v`; emacs and vi insert modes):
`PASTE_IMAGE_COMMAND` if set (its stdout is the image), else the first available
of `PASTE_IMAGE_BACKENDS` (`["wayland","x11","kitty"]`):

| backend | when | command |
|---|---|---|
| wayland | `WAYLAND_DISPLAY` set | `wl-paste --type image/png` |
| x11 | `DISPLAY` set | `xclip -selection clipboard -t image/png -o` |
| kitty | `TERM=xterm-kitty`, works over ssh | `kitten clipboard -g -m image/png /dev/stdout` |

Over ssh without kitty, set `PASTE_IMAGE_COMMAND` to something that prints the
image, or attach a file with `@path`. Timeout `PASTE_IMAGE_TIMEOUT` (5 s). Output
that is not an image by magic bytes is refused. Failures: `CLIPBOARD_NONE` ("No
clipboard: no Wayland or X11 display…"), `CLIPBOARD_TOOL_MISSING`,
`CLIPBOARD_READ_FAILED`, `CLIPBOARD_NO_IMAGE`.

The bytes stay in process memory and the image is one part of the line at the
cursor, drawn `[image #N]`; the label stays in the text and its stub is `VISUAL_FILE [image #N] mime=… size=…`.

**Sending**: vision from `VISION` (unset → inferred). With vision,
`imagefit.fit` keeps images ≤ 2000 px and ≤ 3.75 MiB as they are, else re-encodes
or resizes and adds `[Image: original WxH, displayed at wxh. Multiply coordinates
by S …]`. The file on disk is never changed. A text-only model gets `[Not shown to
you: this model accepts text only, so the attached image was dropped.]`.

**Storage**: `var/cache/images/<sha256>` once, hard-linked into each chat's
`images/<sha256>` before the record is written. Records carry
`"media":[{"type":"media","sha256","mime","size"}]` on the user or tool message.

## Reminders (`<js-reminder>`)

Format: `<js-reminder>TEXT</js-reminder>`, no attributes (the env block's
`welcome-to` is the exception). Text comes from `defaults/etc/snippets/<name>.md`
(overridable through the layer chain, `{{NAME}}` holes filled once; a missing
snippet is a hard error). `hookexec.reminder()` defuses a `</js-reminder>` in
command output as `<\/js-reminder>`.

| kind | snippet / source | delivered as |
|---|---|---|
| env / welcome block | the agent's `02-env.md`: `<js-reminder welcome-to="!{sh hostname}">` + envctx output | part of the **system prompt**, frozen in the `system:` mark; a resume does not refresh it. `-i`/`--no-shell-history` drops its recent-shell block for a run |
| prompt changed | `prompt-changed.md` | queued onto the next user message at launch (REPL and saved `-p`), again at the next launch when none was sent |
| turn cut off | `turn-cut-off.md` | queued onto the next user message |
| tool call stopped with Esc or ^C | `tool-stopped.md` | after the call's result, or as it |
| turn stopped with Esc or ^C | `turn-interrupted.md` | a user message after the turn |
| mode switch (REPL ↔ `-p`) | `mode-switch.md` + `mode-presence-*.md` | appended to the user message |
| agent switch (`/agent NAME`, `--agent` on a chat of another) | `agent-changed.md` | appended to the user message |
| model switch | `model-changed.md` | appended to the user message |
| `/cd`, `/jail add`, `/jail drop` | `working-directory.md`, `jail-path-added.md`, `jail-path-removed.md` | queued |
| `/exec`, `on EVENT exec` output | `hookexec.reminder` | queued (REPL) |
| background task finished / cancelled | `background-task-finished.md` | steered user message at the next tool boundary, or a wake turn (`SUBAGENT_WAKE`) |
| skill offered when a file is touched | `skill-offer.md` | prepended to the read/write/patch **tool result**, once per skill per session |
| `/quit NOTE` | `<js-reminder>User closed the client with the message: …</js-reminder>` | appended to the last user message, or added as one |

There is no date-change reminder; the clock is only in the frozen env block.

Queued notes ride on the next user message as `\n\n<js-reminder>…</js-reminder>`
(`attach.with_note`); if a turn is dropped before progress, they go back in the
queue.

Reminders are message content, so they are stored in `session.jsonl` and shown in
`session.txt`. `memory.HARNESS_USER_TAGS` = `js-reminder`, `compaction-summary`,
`post-compaction-files`: a user message whose content **starts** with `<tag>` is
harness text. Only the picker preview, the turn counts and `memory.turn_cut_off` filter
on it.
When mining, strip `<js-reminder>…</js-reminder>` blocks from user text and skip
messages that start with one of those tags.

## "Memory"

- `js/memory.py` is **the session journal** (append, replay, marks), not a memory
  feature. The name is historical (`load_replay_messages(memory_file)`).
- js has **no cross-session memory**. Nothing is injected into a first message; there is no memory file under the home
  and no `MEMORY*` setting.
- What carries over between turns is the replayed history; across sessions, only
  what an agent writes to files (notes, `JS.md`, skills, saved toolbox tools).

## `js/messages.py`

"Every string js shows the operator, by name." Each entry is
`NAME = Message("template {hole}", banner=True|False)` (about a thousand, grouped
under `# --- Section ---` comments), plus some bare string constants
(`PASTE_MARKER_LINES`, `IMAGE_PLACEHOLDER`, config error texts). `ENTRIES` maps
names to messages; `/fset NAME` styles one. Code calls `msgs.say(ENTRY, **f)`
(stdout), `msgs.warn(ENTRY, …)` (stderr) or `ENTRY.said(…)`.

Text the **model** reads is not here: reminders are in `defaults/etc/snippets/`, tool
descriptions in `tool_descriptions/*.md`.

- Find a message: `rg -n 'words you saw' js/messages.py` → its NAME, then
  `rg -n '\bNAME\b' js` → the callers.
- Add one: a new `NAME = Message(…)` under the right section, used from code. Do
  not hardcode operator text in other modules.
