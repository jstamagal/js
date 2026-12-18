# Tools Reference

This file describes the public tool surface. The exact model-facing contract
text lives in `defaults/tool_descriptions/*.md`, cut to what the model can
act on.

## Core Filesystem Tools

### `read`

Reads one file.

Parameters:

- `file_path`: required path.
- `start_line`, `end_line`: optional inclusive 1-based line range for text
  files.
- `start_byte`, `end_byte`: optional byte range: `start_byte` is a 0-based
  offset and `end_byte` the offset one past the last byte. A negative or
  non-integer offset is an error. Given a line range too, the line range is
  read and the result says the byte range was not.
- `show_line_numbers`: default true.

A nested `range` object with the same fields, `offset`/`limit` (first line,
line count) and `line_start`/`line_end` are read as line ranges too
(`prepare_read_arguments` in `js/toolkit/fs.py`).

A byte-range read returns raw text, no line prefixes, at most half the tighter
of `TOOL_RESULT_INLINE_MAX` and `TOOL_RESULT_MAX`
per call, so a page is never spilled again. Both ends move back to a UTF-8
character start, and a footer names the offsets returned and the `range` that
continues. A file over `FILE_BYTES_MAX` is read by seeking to the page,
and that read authorizes no edit; within the limit, the lines a page shows whole
count as read for `patch`.

A tool result over `TOOL_RESULT_INLINE_MAX` is spilled to the chat's
`tool-results/` (`~/.js/tmp/tool-results/` for a run that saves no
chat) and replaced by a preview plus a notice naming
the file and the `range` that continues past the preview: always a byte range,
plus a line range when the result has more than one line. A single-line
payload, such as a JSON tool response, is reachable only by byte range.

Text output lines are prefixed with their line number:

```text
12|line content
```

The prefix is not file content. Do not include it in `patch` strings.

A line read that repeats an earlier one (same file content, same lines, same
`show_line_numbers`) returns a one-line note naming the earlier read's call id
instead of the lines, and counts as reading them. It does so only while that
earlier result is in the history the model sees, whole: a result that was
clipped, spilled, cleared by compaction or summarised away is not repeated, and
the lines come back in full. Any write, patch or undo of the file starts over.

Images return either a vision-disabled text stub or an internal image marker
that the runtime expands for vision models. An image is never refused for its
size: one over 2000 px on a side is sent scaled to fit 2000 x 2000 (aspect
kept), and one over 3.75 MiB is re-encoded smaller (palette PNG, then JPEG at
falling quality), as Claude Code does. The text then says
`[Image: original WxH, displayed at wxh. Multiply coordinates by N ...]`; the
file on disk is unchanged. Attachments, pasted images and tool image blocks
are fitted the same way. PDFs use `pdftotext` and are refused when the file
exceeds `FILE_BYTES_MAX`.

A notebook (`.ipynb`) read without a range shows its cells: index, id (the
nbformat `id`, or a collision-free `cell-N` positional name before the first
edit of an older notebook), type, execution
count and source, then each output summarised. A stream or `text/plain`
output shows at most `NOTEBOOK_OUTPUT_LINES_MAX` lines; other MIME types show only
their size; an error shows `ename: evalue`. That read records the file's hash
for `notebook_edit` and `write`, but no line coverage: a `patch` of the raw
JSON needs a ranged read, which returns the raw JSON. A `.ipynb` that is not a
notebook is read as text.

### `notebook_edit`

Changes one cell of a notebook by id.

Parameters:

- `file_path`
- `cell_id`: the cell to replace or delete, or to insert after; an insert
  without one goes to the top.
- `new_source`: the cell's whole new source; not used by `delete`.
- `cell_type`: `code`, `markdown` or `raw`; required by `insert`, and on
  `replace` it changes the cell's type.
- `edit_mode`: `replace` (default), `insert` or `delete`.

It needs a prior `read` of the notebook, and the file's hash must still match
that read. A replaced code cell gets empty outputs and a null execution count.
The first edit persists all displayed cell ids, upgrading nbformat 4 versions
older than 4.5 to 4.5. An inserted cell gets a new 8-hex id. Later edits keep
addressing the same cells after insertions or deletions. The JSON keeps its
key order, indent and line endings. The notebook is
snapshotted for `undo`, and after the edit the new hash counts as read, so
edits in a row need no second read.

### `write`

Creates, appends to, or replaces a file.

Parameters:

- `file_path`
- `content`
- `overwrite`
- `expected_hash`
- `from_held`
- `append`

Replacing an existing file requires a prior `read` of it; one page of the file
is enough, and a read earlier in the session counts after a restart. The
file's hash must still match the one the read saw, and the previous state is
snapshotted for `undo`. With `WRITE_REQUIRE_OVERWRITE` on, the call must also
set `overwrite=true`.

A write that fails, before or after its arguments parse, keeps content of at
least `HELD_WRITE_MIN` bytes in `~/.js/tmp/held` (the jail's `~/.js/tmp` under
`-C`, mode 0600) and its ERROR names a held id, the call that finishes the
write, and where the model is: agent, model, cwd, jail root and writable paths,
and whether the target exists and was read. A jail refusal also names a path
under the cwd. For an unread existing file, the recovery hint asks for a read
before the retry. `from_held` writes the held content, through the same checks,
and deletes it once written. Arguments cut off inside `content` hold the part
that arrived; `from_held` with `append=true` adds `content` after it. `append`
alone adds `content` to the end of the file without a prior read. Held content goes when js exits
and after `HELD_TTL` seconds.

### `patch`

Performs exact replacements in one file, one or many.

Parameters:

- `file_path`
- `old_string`
- `new_string`
- `replace_all`
- `edits`: list of `{old_string, new_string, replace_all?}`, used instead of
  `old_string`/`new_string`

Requires a prior `read` that showed every line an edit touches.

When a `write` over an existing file or a `patch` finds the file changed on disk since
the read (the hash differs), the call writes nothing. js keeps the bytes each
read saw, so the error carries the diff from that content to the current one
and names both hashes. Lines the model had seen that the change left alone stay
seen at their new line numbers, and the lines the diff shows count as read, so
the retry needs no second `read`. A diff larger than half the tighter of
`TOOL_RESULT_INLINE_MAX` and `TOOL_RESULT_MAX` is
replaced by the changed line numbers. `patch` then stays gated on those lines
until they are read; an overwrite retry goes through and discards them, and
`undo` brings them back.

When `old_string` is not in the file exactly, it is matched again in a
normalised view of both: trailing whitespace dropped from every line, smart
quotes read as `'` and `"`, Unicode dashes and minus as `-`, and no-break and
typographic spaces as a space. The replacement is applied over the original
text. Every line of `old_string` that `new_string` keeps is written back from
the file, byte for byte, and within a changed line the characters the edit kept
come from the file too, so a smart quote the model typed as `"` stays a smart
quote. A kept character stays ASCII where the edit inserts the same ASCII
character beside it, so an en dash lengthened to `--` becomes `--`. Whitespace
at the end of `old_string`, or a first line of only whitespace, takes in up to
as much whitespace from the file as it holds, so an `old_string` that ends with
the next line's indentation leaves that line as it was. The result says the
match was normalised. A normalised match whose replacement would leave the file
as it is is refused. With `replace_all`, the fallback runs only when there is
no exact occurrence: one exact occurrence means only exact occurrences are
replaced, and the result's count shows how many.

Each edit fails when its old string is absent, on
multiple matches without `replace_all=true`, and when `old_string` equals
`new_string` (also after line-ending normalization, which would leave the file
unchanged). Overlapping occurrences count as separate matches, so `aba` in
`ababa` needs `replace_all=true` (which then rewrites non-overlapping matches).

`edits` applies its replacements in order, each seeing the previous one's
result, and is atomic: any failure writes nothing and the error names the
offending edit by position. Passing `edits` together with the scalar
`old_string`/`new_string`/`replace_all` arguments is an error. A successful call
writes once and snapshots once, so one `undo` reverts the whole call.

### `remove`

Trashes or removes a file or directory.

Parameters:

- `path`
- `permanent`: delete directly instead of trashing (default `false`)

By default, sends targets up to the configured `TRASH_BYTES_MAX` to
`trash`/`trash-put`. Confirm with the operator before setting `permanent=true`
for a larger target, since that deletion cannot be undone. Permanent deletion
works without a trash command or trash directory. Removal snapshots targets
at or below the configured limit for `undo`. Symlinks are removed as symlinks.

With `REMOVE_TRASH off`, every removal is direct, even with `permanent=false`.
Targets above `TRASH_BYTES_MAX` are deleted without a restorable snapshot.
Confirm with the operator before removing a target above that limit.

### `undo`

Restores the latest snapshot for a path.

Parameters:

- `path`

Can restore files, symlinks, created-file nonexistence, and directory snapshots.
New snapshots preserve file/directory permission modes and symlink targets
inside directory trees. Ownership, timestamps, and extended attributes are not
restored; older snapshots without modes restore content only.
Successful restoration consumes one entry; a filesystem error retains the
snapshot for retry. Unusable entries (including failed captures) are discarded
one at a time with an error, without changing the path. Retry to reach older
history. Saved sessions persist snapshots across restarts, subject to the
bounded store's retention and size limits.

### `fs_search`

Regex search over local files, backed by ripgrep.

Parameters:

- `pattern`: required; a content regex, or a filename glob when `output_mode`
  is `files`.
- `path`: file or directory, default the current working directory.
- `glob`: optional filename filter. A positive glob is a ripgrep whitelist that
  overrides ignore rules; a negated glob only filters.
- `output_mode`: `files`, `files_with_matches` (default), `content`, or `count`.
- `before_context`: lines before each match in `content` mode.
- `after_context`: lines after each match in `content` mode.
- `context_lines`: lines before and after each match in `content` mode.
- `show_line_numbers`: default true.
- `case_insensitive`: default false.
- `file_type`: ripgrep type name or bare extension, e.g. `rust` or `py`. Cannot
  be combined with a positive glob.
- `head_limit`: maximum entries returned after `offset`; at least 1.
- `offset`: entries to skip.
- `multiline`: allow the regex to span line breaks.

Ignored paths follow ripgrep's rules (`.gitignore`, `.ignore`, `.rgignore`) and
hidden paths are skipped unless named by `path` or a dot-leading glob; binary
files are skipped in content modes. Results are absolute paths, `content` lines
are `path:line:text`, and bytes that are not valid UTF-8 render as `\xNN`. When
more matches exist than `head_limit`, the result ends with a continuation note.

### `lsp`

Asks a language server about one file. Lazy in the default agent.

Parameters:

- `operation`: `diagnostics`, `definition`, `references` or `hover`.
- `file_path`
- `line`: 1-based; used by every operation but `diagnostics`.
- `character`: 1-based column on that line, or instead
- `symbol`: text on that line; the position is its first occurrence.

`LSP_SERVERS` lists the servers: `{name, command, extensions, roots}`. The
first entry that serves the file's extension and whose `command[0]` is on PATH
is used; by default basedpyright, then pyright, for Python, rust-analyzer,
gopls and typescript-language-server. A file no entry serves, or whose servers
are all missing, returns one ERROR line naming them.

The workspace root is the nearest directory holding one of the entry's
`roots` files, else the nearest holding `.git`, else the working directory
when it holds the file, else the file's directory. The operator's home, any
directory above it, and `/` are never a root unless `LSP_ALLOW_HOME_ROOT` is
on; the search stops at home. One server runs per entry, root and jail for the life of the
process.

Each call sends the file's content from disk: `didOpen` the first time, then
`didChange` (whole text) and `didSave` when it changed. Other files the server
has open are resent when they changed, and closed when they are gone.
`diagnostics` waits for the server to publish for the new version, then
0.3 s more for later publishes; an unchanged file returns the last ones at
once. Nothing within `LSP_TIMEOUT` returns a line saying so, not an empty
list. Positions are converted between code point columns and LSP's UTF-16
offsets both ways.

Under `-C` the server runs in the jail with all of js's environment, or with
`PARANOID_MODE on` only the names in `SHELL_ENV_KEEP`, and `JAIL_ENV` on top;
the command's directory and the symlinks it
resolves through are bound back. A server that needs more (its runtime, a
toolchain) gets it through `JAIL_BIND`.

## Process And Network

### `shell`

Runs a command through the system shell.

Parameters:

- `command`
- `cwd`
- `timeout` — seconds the call blocks before returning a handle (default
  `SHELL_WAIT`, 120). The command is never killed by this.
- `action` — `run` (default), `poll`, `wait`, `kill`
- `handle` — job id for `poll`/`wait`/`kill`; defaults to the latest running job
- `keep_ansi`
- `env`
- `description`

A finished command comes back as its output, stderr merged in as written,
then one line `[exit N, X.Xs]`. A command that outlives the wait comes back
as its output so far and a `[still running after Ns: handle N, …]` line, and
keeps running. `poll` returns new output without blocking,
`wait` blocks up to `timeout` more seconds, `kill` stops the whole process
tree. Finished jobs are kept for five more calls so a late `poll` still finds
its output. Live jobs are killed when js exits. When ^C cancels the turn, the
command a `run` or `wait` call is blocked on is killed with it; jobs that
already came back as a handle keep running.

The command's stdin is `/dev/null` and it has no controlling terminal, so it
never reads the keystrokes meant for js's input line.

`shell` runs `SHELL_PROGRAM` (default `bash`) with `-c`; bash and zsh run as
login shells (`-l`), so PATH is what the profile makes it, with `tools/bin`
put back first while `SHELL_MANAGED_PATH` is on. A pipeline exits with its
last stage, as in a terminal. When a simple command returns an exit listed in
`SHELL_ANSWER_EXITS` (for example, grep exits 1 when nothing matches), the
call's row counts it as an answer of no; the model sees only the exit. This
also covers an unconditional guard such as `true && grep pattern file`, and a
plain `|` pipeline that printed nothing whose last stage matches the table
and whose other stages have recognized forms.

The command gets all of js's environment, with the resolved `JS_HOME` and
`JS_WORK`; the `env` parameter changes nothing. With `PARANOID_MODE on` it
gets only the names in `SHELL_ENV_KEEP` and the `env` parameter (plus
`JS_HOME`, `JS_WORK`, `RUSTUP_HOME` and `CARGO_HOME`), and when the command
text references (`$NAME`, `${NAME}`) a variable that js has but the command's
environment does not, the result carries an
`environment=filtered unset=NAME allowed=… present=…` line before the output.

Use `cwd` instead of writing `cd ... && ...` in the command.

Under `js -C DIR` the command runs under bubblewrap (`js/jail.py`): DIR
read-write at its real path, the system read-only, `/home`, the home,
`/run/user` and network filesystems empty except the `PATH` directories under
them (read-only) and the `JAIL_BIND` entries, the `JAIL_HIDE` paths empty
whatever shows them, a `/tmp` and `~/.js/tmp` private
to the js process (`PATH` directories under the host `/tmp` bound in read-only),
the network shared, `--die-with-parent`, and a Landlock domain
(`jail._SOCKET_GUARD`) that refuses to connect the command to the daemon
sockets (`jail.DAEMON_SOCKETS`: docker, containerd, podman, libvirt, incus,
lxd), to unix sockets inside a `JAIL_BIND` or `/add` path, or to abstract
unix sockets (X11), made outside the jail. `kernel`,
`terminal_session` and the wiki converters run in the same jail. The file tools
refuse paths outside DIR and the bound paths with one `ERROR` line.

### `fetch`

Fetches HTTP/HTTPS or `file://` content.

Parameters:

- `url`
- `raw`
- `method`
- `headers`: object of name→value or a list of `"Name: value"` strings
- `body`
- `json_body`
- `save`: path to write the response body to instead of returning it inline

HTML is converted to text unless `raw=true`. Inline output is capped by
`TOOL_RESULT_MAX`. A download streams to disk and returns
`SAVED_RESPONSE path=... size=...`; it is bounded by
`DOWNLOAD_MAX`, which defaults to `0`, meaning unlimited.

Saved GET responses, binary responses, and bodies over the inline result budget
are transferred through the managed aria2c (`tools/bin/aria2c`, see
[managed-toolkit.md](managed-toolkit.md)) with segmentation, retry, resume,
and atomic destination replacement. Missing aria2c prints a `URLLIB_FALLBACK`
line on stderr, once per purpose per process, before urllib handles the
transfer.

## Search And Docs

The keys below are read from the environment, which `js` fills from `.env`
files at startup when a name is unset — see
[configuration-and-sessions.md](configuration-and-sessions.md).

### `serper_search`

Runs Google-style keyword search through Serper. Use it for current facts,
exact phrases, names, error messages, and recent events.

Parameters:

- `query`: required search terms.
- `num`: result count, default `8`.

Returns an answer box when available, followed by numbered titles, URLs, and
snippets. Requires `SERPER_API_KEY`.

### `tavily_search`

Searches through Tavily and returns extracted page content plus its synthesized
answer when available. Use it for research questions and comparisons where
snippets alone are not enough.

Parameters:

- `query`: required question or search terms.
- `max_results`: result count, default `8`.

Requires `TAVILY_API_KEY`.

### `exa_search`

Runs semantic search through Exa. Use natural-language descriptions when the
right page or concept is known by meaning rather than exact keywords.

Parameters:

- `query`: required description of what to find.
- `num`: result count, default `8`.
- `text_chars`: extracted text per result, default `1500`.

Returns numbered titles, URLs, and page text. Requires `EXA_API_KEY`.

### `grok_search`

Hands a question to Grok with xAI's server-side web search and returns Grok's
answer, its cited URLs, and how many searches it ran. Grok is only the search
engine; the agent's own model is unchanged. It posts to
`<base>/v1/responses` of a CLIProxyAPI logged in to xAI.

Parameters:

- `question`: required, a full question.
- `allowed_domains` / `excluded_domains`: at most 5 each, sent as the
  `web_search` tool's `filters`.
- `x_search`: also search X, default `true`.

Base URL and key come from the saved `cpa` login (CLIProxyAPI); the model is
`GROK_SEARCH_MODEL` (`grok-4.7`) and the timeout `GROK_SEARCH_TIMEOUT` (900 s).
Without that login it returns one ERROR line
saying so, and is left off the agent's tools; otherwise it sends the request
and a wrong endpoint answers with its own error. The endpoint is checked once,
by `js --login`: a `cpa` login whose `GET /` does not answer
`"CLI Proxy API Server"` is saved with a warning that grok_search and other
cpa-only features will not work through it.

### `docs_search`

Resolves a library through Context7 and fetches current documentation snippets.
Use it before coding against libraries, frameworks, SDKs, or APIs.

Parameters:

- `library`: required library name.
- `topic`: optional documentation area to narrow the result.
- `tokens`: approximate output budget, default `4000`.

Returns the matched Context7 library id and documentation text. An optional
`CONTEXT7_API_KEY` raises rate limits; anonymous access still works.

### `browse`

Reads a JavaScript-rendered page through the `obscura` browser. Use it when a
static HTTP fetch returns an empty shell or when a page is a single-page app.

Parameters:

- `url`: required page URL.
- `dump`: `markdown`, `text`, `html`, `links`, `original`, `assets` or
  `cookies`; default `markdown`.
- `screenshot`: optional `.png` path; the call then saves a picture of the
  settled page and returns only a `SCREENSHOT path=... size=...` line, with no
  dump.

Private and localhost IP literals are allowed automatically. This tool cannot
render WebGL. `just install` downloads the pinned `obscura`
release asset into `tools/bin` — the stealth build, which carries TLS
impersonation alongside the browser fingerprint — together with the
`obscura-worker` binary it spawns. Before that install, the tool falls back to
PATH.

## Interactive And Visual Tools

### `terminal_session`

Starts and drives commands inside persistent real PTYs. Use it for TUIs,
editors, REPLs, pagers, installers, prompts, and terminal-dependent programs.

Parameters:

- `action`: required; `start`, `send`, `look`, `stop`, or `list`.
- `session`: name, default `main`.
- `command`: shell command required by `start`.
- `text`: literal text for `send`, including commas; sent before `keys`.
- `keys`: comma-separated named keys or legacy text tokens for `send`.
- `cwd`: working directory for `start`.
- `wait_ms`: redraw collection delay, default `700`.
- `cols`, `rows`: terminal dimensions; unset, the `TERMINAL_COLUMNS` and `TERMINAL_ROWS` settings.

Named input includes Enter, Tab, Shift-Tab, Escape, arrows, navigation keys,
Ctrl-A through Ctrl-Z, Alt-prefixed keys (`alt-x`, `alt-enter`), and F1 through
F12. Use `text="echo a, b"`, `keys="enter"` for a command containing commas.
Results include the rendered screen, cursor, changed-line count, and process
status. Each session continuously consumes output between tool calls; only
the rendered screen is retained. Sessions are isolated per `ToolContext`, and
stopping a session also stops its output reader.

### `terminal_snapshot`

Renders an existing `terminal_session` screen to a PNG. It is separate from
terminal control so callers only pay for an image when layout, colour, borders,
wrapping, clipping, or blank-screen diagnosis matters.

Parameters:

- `session`: existing session name, default `main`.
- `output_path`: optional `.png` destination.
- `wait_ms`: pending-redraw collection delay, default `100`.

Default output lands in the chat's `probes/terminal/` (`~/.js/var/lib/probes/terminal/` for a run that saves no chat), never in the working
directory. The result follows the standard js image contract: `IMAGE_RESULT`
when vision is enabled, otherwise a visual-file metadata stub.

### `browser_probe`

Launches Playwright Chromium with SwiftShader/WebGL support, opens an HTTP(S)
URL or serves a local HTML target, interacts with visible controls, and saves
screenshots into a unique run directory. The Playwright backend is optional
because upstream publishes no musllinux wheels; `just` enables it automatically
on supported platforms.

Parameters:

- `target`: required URL, local HTML file, or local directory.
- `click`: optional `>`-separated regex chain for visible buttons or links.
- `press`: optional keyboard key to hold after clicks.
- `output_dir`: optional parent directory for generated frames; default the chat's `probes/browser/` (`~/.js/var/lib/probes/browser/` for a run that saves no chat).
- `settle_ms`: wait after load and clicks, default `1200`.
- `hold_ms`: key-hold duration, default `1600`.
- `viewport_width`, `viewport_height`: defaults `1280` by `800`.

It captures the largest substantial visible canvas when present, otherwise the
page. Reports frame paths and dimensions, dominant colour share, unique colour
count, changed-pixel percentages, WebGL availability and renderer, console
errors, and uncaught page errors. Use `read` on returned PNG paths for vision.
Use `browse` instead when rendered text or links are sufficient.

## Meta Tools

### `plan`

Writes a markdown plan in the chat's `plans/` (`~/.js/var/lib/plans/` for a run that saves no chat).

Parameters:

- `plan_name`
- `version`
- `content`
- `overwrite`: replace an existing plan of that name and version; without it
  the call is refused.

### `skill`

Loads a skill's instructions by name. The tool publishes an `<available_skills>`
block and a name enum when they fit within 8 KiB. For larger catalogs, look up
descriptions with `tool_discovery` and `kind="skill"`. With no skill to load,
the tool is left off the turn. The result is a `<skill_content>` block:
the body without frontmatter, `Skill directory: <dir>` (relative paths in the
body resolve against it), a `<skill_resources>` list of the other files under
the directory (the first 50), and which declared tools were loaded or are
unavailable. Microcompaction does not clear a `<skill_content>` result.
A skill whose frontmatter sets `disable-model-invocation: true` is user-only:
it is not listed, the tool refuses it and the user loads it with `/skill <name>`
in the REPL. The built-in skills in `defaults/skills/` are the lowest layer. A
skill named in `SKILLS_DISABLED` is not listed and the tool refuses it like an
unknown name. A skill's `name` should be lowercase letters, digits and single
hyphens, at most 64 characters, and match its directory; one that breaks either
rule loads with a warning.

A skill whose frontmatter sets `paths:` (a list of globs, or one string of
comma-separated globs) is path-scoped. Globs may be unquoted (`paths: *.rs`,
`- *.rs`), and `{a,b}` braces expand (`src/*.{ts,tsx}`). The first time `read`,
`patch` or `write` succeeds on a file that matches, the tool result starts with
one `<js-reminder>` that names the skill, its description and the
`tool_discovery {"load":"skill:<name>"}` call. It goes first so a result spilled
past `TOOL_RESULT_INLINE_MAX` or clipped still shows it. Each skill
is offered once per session: the record lives in the session's tool-surface
mark, so it survives later turns, compaction and resume, and a `/reset` clears
it. A skill already loaded, through `tool_discovery`, the `skill` tool or the
user's `/skill`, is not offered. Globs match the path relative to the working directory,
as in `.gitignore`: a pattern without a `/` matches a name at any depth
(`*.rs`), a pattern with one is anchored (`src/**/*.ts`), a directory pattern
matches everything under it, and files outside the working directory match
nothing. `paths: ['**']` scopes nothing and is ignored.

Parameters:

- `name`

### `task`

Runs one or more subagent tasks.

Parameters:

- `tasks`: list of strings; required to start workers
- `agent_id`: required to run tasks; an agent under `subagents/`, by its
  name there (`coder`) or whole (`subagents/coder`). The description lists
  every agent under `subagents/` with its `description:`. A missing name, or
  any other agent, is refused with an ERROR that lists them
- `session_id`: optional child session id
- `model`, `reasoning`: optional model and effort for the workers and what
  they start; only on the main agent's tool, and absent when
  `SUBAGENT_MODEL_LOCK` is on
- `background`: return a handle at once while the workers keep running
- `action`: `run` (default), `poll`, `wait` or `kill`
- `handle`: the background task for `poll`/`wait`/`kill`; defaults to the
  latest running one
- `timeout`: seconds `wait` blocks

Tasks inside one call run concurrently. Results are returned in input order.
Workers inherit the parent turn's effective configuration and shared instruction
files, subject to worker persona and model-selection rules. An agent outside
`subagents/`, or a missing one, returns an error naming it without starting a
worker or creating/resuming its session.

### `generate`

Generates media through `js generate`'s own pipeline (`js/generate_cli.py`:
`read_args`, then `run`): images, video, speech, transcripts, music and sound
effects. Each parameter is one `js generate` option and a call is that
command line, so it checks and routes as the command does. Relative paths
are read from the call's directory, and the default output is `out.<ext>`
there.

Parameters: `operation` (`t2i`, `i2i`, `t2v`, `i2v`, `r2v`, `v2v`,
`extend-video`, `tts`, `stt`, `music`, `sfx`), `prompt`, `model`, `url`,
`space`, `api_name`, `params`, `output`, `format`, `count`, `dry_run`,
`enhance`, `writer`, `enhance_model`, `enhance_url`, `image`, `ref`, `mask`,
`markup`, `size`, `quality`, `background`, `aspect_ratio`, `resolution`,
`video`, `first_frame`, `last_frame`, `keyframe`, `audio`, `duration`,
`submit_only`, `resume`, `audio_file`, `timestamps`, `diarize`,
`list_voices`, `voice`, `instructions`, `language`, `composition_plan`,
`lyrics`, `instrumental`, `loop`.

It returns each file written (one absolute path per line), `job ID` for
`submit_only`, the text of a transcript or voice list without `output`, or
the request as JSON with `dry_run`; then `cost $X` when the provider reports
a cost, as the command prints it. `writer` names a prompt writer under
`media-agents/` (`h3-image` or `media-agents/h3-image`); any other agent is
refused. Without `writer`, `enhance` picks the stock writer for the target
(`generate_writer.stock_writer`). When ^C cancels the turn, the call's HTTP
connections are shut down (`generate_files.Network`) and it returns
`ERROR: cancelled`, with `job ID (resume=ID fetches it)` when the provider
already took the job.

## Persistent Kernel Tools

`kernel` and `toolbox` are the other side of js from the curated tool surface:
instead of handing an agent forty fixed tools, hand it a stateful Python REPL and
let it build its own. They do not replace the hardened tools, do not wrap them,
and do not import their rails.

An agent has them when its agent.yaml lists them, like any other tool. Both
need `jupyter_client` and `ipykernel`, the `kernel` extra: `just install` and
`just sync` put it in this checkout's project venv, except on Termux. Without
them the tools return one ERROR naming the missing package instead of a
traceback, and the rest of js is unaffected.

### `kernel`

Executes Python in a persistent IPython kernel. One kernel per ToolContext, held
for the life of the session, so a function defined in call 3 is callable in call
30.

Parameters:

- `code`: the Python to run. Empty `code` reports the namespace and runs nothing.
- `action`: `run` (default), `poll`, `interrupt`, or `wait`.
- `handle`: the cell a `poll`/`interrupt`/`wait` acts on; defaults to the running
  or most recently submitted cell.
- `timeout`: the longest one call blocks, default 120.
- `restart`: kill and restart, destroying every definition.
- `verbosity`: `quiet`, `normal`, or `verbose` for this call's terminal render.

A cell is submitted with a bounded wait (`PYTHON_KERNEL_WAIT`, capped by
`timeout`). A cell that finishes inside the wait returns whole; one still running
returns a `HANDLE <id> RUNNING` line and whatever it has printed so far, and the
agent polls or waits for the rest instead of blocking the turn. A new `code`
submitted while a cell runs is refused — `ERROR: the previous cell is still
running (<first line>); interrupt it or wait` — never queued behind it. Output
that arrives between polls is buffered per handle and delivered on the next one.
`restart` clears every handle.

Every result for a finished cell carries a `NAMESPACE` line naming the functions
and classes this session defined, re-derived from the kernel on every call rather
than remembered. That is what makes the tool survive compaction: the transcript
that defined `parse_log` may be gone, the listing is not. New definitions also
get a `DEFINED` line, deletions a `GONE` line.

A `wait` that exceeds `timeout`, an `action="interrupt"`, and Ctrl-C on the turn
that submitted the cell all SIGINT the cell, exactly like Ctrl-C in a notebook —
never a restart. The cell dies, the namespace lives. A signalled cell that is
still running is signalled again every second (`RESIGNAL_INTERVAL`), since the
kernel can record a SIGINT without waking a cell blocked in `time.sleep`. A cell blocked in a syscall
that ignores SIGINT (a DNS lookup on a dead resolver is the observed case) is
cleared only by `restart=true`. A kernel that actually dies is reported as such,
naming the cell, instead of blocking until the deadline. Image output (matplotlib
and friends) is written under the chat's `kernel/<run>/` (`~/.js/tmp/kernel/<run>/` for a run that saves no chat) and reported as
`IMAGE <path>`; the kernel process's own stderr goes to `kernel.log` in the same
directory, never the terminal. The kernel's sockets are unix sockets in a
private `js-kernel-*` directory under the temp dir, removed at shutdown, so two
js processes starting kernels at once cannot be handed the same TCP port.
The result string is capped by `TOOL_RESULT_MAX` with the standard
truncation marker.

Ctrl-C on a turn that has a kernel cell in flight interrupts that cell before the
runtime abandons the worker running the tool call, so the next call does not
queue behind a cell nobody is watching. The interrupt-on-cancel hook is
`interrupt_inflight(context)` in `js/toolkit/python_kernel.py`, called from the
runtime's cancel path (`js/turn_dispatch.py`).

Cells run in the interpreter running js, never in a venv of their own: the
`python3` kernelspec's `python` argv is replaced with `sys.executable`, so the
`js` on PATH and `just run` both give cells this checkout's project venv. A
module installed into some other project's venv is not importable in a cell. To
add a package to the kernel's environment, read `sys.executable` in a cell and
install with `uv pip install --python <that path> <package>`; inexact syncs
preserve it, while an exact `uv sync` removes what `uv.lock` does not list.

Cells run inside a live asyncio loop: `await` works at cell top level,
`asyncio.run(...)` and `loop.run_until_complete(...)` raise `RuntimeError: This
event loop is already running` in a cell, and `import nest_asyncio` fails there.
A cell that waits on the kernel's own loop — a sync wrapper calling
`run_coroutine_threadsafe(...).result()` is the shape reproduced from the
2026-08-11 session — blocks until it is interrupted, and the tool returns a
handle for it instead of stalling the turn; the next `code` is refused as still
running, and `action="interrupt"` clears it. `restart` is only for a cell stuck
in a syscall SIGINT cannot reach.

A cell calls js tools through `tools`, which js binds in the kernel namespace
at start and after every restart: `tools.read("setup.py")`,
`tools.fs_search(pattern="TODO")`. Keyword arguments are the tool's parameters;
positional ones fill them in schema order. The result comes back as a Python
value — the text the model would have received, uncapped — and a result that
starts with `ERROR` raises `tools.ToolError` carrying that text. A tool that
returns content it was asked for marks it `core.Output` (`read` does for a
file's lines and byte ranges), and that is a value even when the content
starts with `ERROR`.
`tools.names()` lists what a cell can call; `tools.call(name, ...)` takes a name
that is not an identifier.

The kernel is a separate process, so the bridge is a unix socket (`tools.sock`)
in the session's private `js-kernel-*` directory, which the `-C` jail already
binds into the kernel. `python_kernel_client.py` is sent to the kernel as a cell and
talks to it; `python_kernel_bridge.py` serves it in the js process, one request at a
time, and checks a per-session token. A call runs as a direct call does: the
registry the `kernel` call was dispatched through resolves the name (so a cell
reaches the agent's surface and nothing else), the arguments are checked
against the schema and the tools.yaml argument bans, and the handler runs with
the live ToolContext. Jail confinement, read-before-write and read coverage are
therefore the same: a file a cell read counts as read for a later `patch`.
`kernel` and `toolbox` (they run cells in the busy kernel), fan-out tools
(`task`) and async handlers (MCP tools, `tool_discovery`) are
refused from a cell. A kernel driven without a dispatch registry — a direct
`kernel()` call from Python — refuses every tool call. A relative path in a
cell's tool call resolves against the ToolContext's cwd, as a direct call's
does, not against the kernel's `os.getcwd()`; after an `os.chdir` in a cell, or
after `/cd` moves js while the kernel keeps its start directory, the two differ.

Each cell call is traced and logged like a direct call: the trace shows the
exchange whole, and the flight log gets `tool_ok`/`tool_exception` with
`"via": "kernel"`. The `on` table of the turn running the `kernel` call
(`ToolContext.tool_call_hooks`) sees each cell call as it sees a direct one:
`tool_call` fires first and a refusal comes back to the cell as
`tools.ToolError` without the tool running; `tool_result` fires after a call
that ran. A kernel started from a subagent answers to the parent's guards.
The bridge serves one request at a time and runs a tool call to its end:
interrupting the cell ends its wait, not the tool, and the cell's next tool
call waits behind it. A cell left running in the background keeps the
ToolContext, registry and trace of the `kernel` call that started it, and its
tool calls are not ordered against the model's direct calls.
Every connection gets a reply; a request or result the bridge cannot handle
comes back as `tools.ToolError`, and results carry any `str`, including the
lone surrogates a non-UTF-8 file name decodes to. If the serving thread stops
anyway, the next `kernel` call or restart serves again on the same socket with
the same token. A kernel that died is shut down, bridge included, before its
replacement starts.

This tool has no opinion about persistence. It does not save, load, or version
anything, and it does not import `toolbox`.

### `toolbox`

Tools that outlive the session, so a tool written by a weak local model on Monday
is loadable, refinable, and re-saveable by a stronger model on Tuesday.

Parameters:

- `action` (required): `list`, `load`, `save`, `history`, `restore`.
- `name`: the tool name — a plain Python identifier matching the definition.
- `note`: for `save`, what changed and why. This is the message the next model
  reads.
- `scope`: `local` or `global`, or left out. See below for where each lands.
- `revision`: for `restore`.
- `source`: an explicit definition, for saving without a live kernel.
- `verbosity`: as for `kernel`.

A fix goes with the tool it fixes: a save with no `scope` under a name the
session already loads writes the next revision of that tool where it lives —
global, shelf or in-project, the nearest when more than one holds the name.
A new name is local unless the save says `global`, like `git config` against
`git config --global`:

```text
save (new name)   -> the project the session is in:
                       its own .js/bin, when that directory exists
                       otherwise <home>/bin/.shelves/<project path hash>/   (its shelf)
save (known name) -> the tool of that name this session loads, where it lives
save scope=local  -> the project, as for a new name; over a global name it
                     starts a local copy that shadows it here
save scope=global -> <home>/bin/
```

The directory is the switch: making `<project>/.js/bin` moves that
project's later saves into it; without one they go to the project's shelf in
the home toolbox. The shelf key is the SHA-256 of the canonical project
path. Old slug-named shelves and their revision history remain on disk.
Because several paths could produce the same old slug, confirm which
project owns the files before moving them and their `.history/` into its
new shelf. A successful local save reports the destination path.
A linked git worktree uses its repository's shelf, not its own
(`paths.worktree_repository` reads the worktree's `.git` file and the
`commondir` it leads to), so a tool saved there is seen from the main checkout
and every other worktree and survives the worktree's removal; when that
repository is no longer where those files say, the worktree has a shelf of its
own. Sessions are still filed under the worktree itself.
The nearest existing `.js/bin` in the project chain is the one written. A
session whose project is the user's home directory has `<home>/bin/` as
its shelf, so its local and global saves land in the same place.

A session reads the global tools (the `*.py` flat at the top of
`<home>/bin/`), then its own shelf, then each project `.js/bin` from
the root down, nearer winning on a name; another project's shelf is never
read. `list` labels each tool `[global]`, `[shelf]` or `[project]`. A
`scope=local` save under a global tool's name starts a local copy that
shadows it in this project, with its own revisions and `.history/`; the global
file is untouched. A saved tool may depend on tools visible at its
destination layer. A global tool can call global tools, and a shelf tool can
call shelf and global tools.

Under isolation (`.isolate`, `--isolate`) nothing in the home is read or
written: the global tools and shelves are not listed, the shipped example is
not seeded, a local save goes to the nearest project `.js/bin` or else the
border's `.js/bin`, and `scope=global` is refused with an `ERROR`.

Each tool is one file with a machine-readable provenance header:

```text
# js-toolbox: {"history":[{"date":"2026-08-10","model":"qwen","note":"first cut","revision":1}],"name":"summarise","revision":1}
```

`save` reads the definition out of the live kernel, resolves the free names it
references against the kernel namespace, and prepends the `import` lines it needs
so the saved file stands alone. A definition that still reads a name the file
would not carry — a session constant, a sibling function, a client built in an
earlier cell — is refused: the ERROR names every one of them and says to save
them as their own tools, inline them, or pass a complete definition in `source`.
Nothing is written and no revision is bumped by a refused save. The same check
runs on an explicit `source`.

`save` never overwrites: revision N is archived to `.history/<name>.rN.py` and
N+1 is written. `restore` rolls back by writing the old body as a *new* revision,
so history is append-only and nothing is ever lost.

One example tool ships with js, `word_frequencies` under
`js/toolkit/toolbox_examples/`. The first `list` or `load` copies it into the
global toolbox (`<config dir>/toolbox/word_frequencies.py`), so a fresh box has
something to read; from then on it is the owner's file, and neither a later run
nor a reinstall overwrites it.

`load` execs every healthy tool file into the kernel, each inside its own
try/except. One broken tool file costs that tool and reports it by name; the rest
of the box loads. Files share one namespace, so a tool may call a sibling; a file
whose module level needs a sibling that has not loaded yet is retried once the
rest are in, so load order does not depend on the names sorting favourably.

### Rendering and verbosity

`kernel` and `toolbox` render what happened to *your terminal* on stderr with
rich — code, output, elapsed, the namespace, save/load activity. stderr so
`js -p '...' | jq` still works.

- `quiet` — errors and interrupts only.
- `normal` — code, merged output, elapsed, namespace, defined/gone.
- `verbose` — stdout/stderr/display split apart, plus kernel lifecycle events.

Set the baseline with `set KERNEL_VERBOSITY <level>` (or `JS_KERNEL_VERBOSITY`);
override one call with the tool's `verbosity` parameter. `set
KERNEL_LINES_MAX <n>` (default 24) caps each rendered section so a
4000-line cell cannot scroll the screen away; the hidden count is shown. The
cap is a fold on the screen, which Ctrl-O unfolds to the whole render; off the
screen (`js -p`) nothing can unfold it, so the render prints whole.

Verbosity governs the terminal render only. The model always receives the full,
identically-shaped result — a display setting that could silently delete the
`NAMESPACE` line would break the property the whole tool rests on.

## Wiki Tools

Installed wiki agents use three deterministic native operations:

### `wiki_convert`

Converts text, structured documents, PDFs, office files, images, and media into
model-readable text or a vault asset embed. Images are OCR'd with `tesseract`
when it is installed; a missing or failed `tesseract` is reported as OCR
unavailable. Images and media are copied into `<vault>/assets/` when `vault` is
given, or into the nearest ancestor directory with a `PURPOSE.md`; with neither,
no copy is made.

### `wiki_write`

Writes a source, entity, concept, or synthesis page with normalized frontmatter,
exact-slug overwrite protection, near-match dedup guards, and vault locking.

### `wiki_finish_ingest`

Closes one top-level inbox unit in order: archive into `Clippings/`, append
`log.md`, then commit when vault is a git repository.

## Lazy Discovery And MCP Controls

### `tool_discovery`

The canonical discovery and load tool. It is emitted whenever the selected
surface has lazy native tools, skills, or MCP servers, tools or controls the
agent's tool list names ([tool-system.md](tool-system.md)). It lists and
loads only those.

Parameters:

- `query`: intent or words to search. Entries rank by BM25: the name (split at `_` and camelCase, plus a few intent words for native tools) counts double, added to the id, source, full description and the schema's property names and descriptions. Plurals fold to their singular; stop words carry no weight. Empty returns an index without descriptions for loadable entries (at most 4 KiB); searches include short descriptions (at most 8 KiB).
- `offset`: continue the same query and filters at `next_offset` when `truncated` is true. Each page has at most 40 entries and reports `total`; very large identifiers are omitted with an explicit count rather than shortened into invalid load ids.
- `kind`: optional `native`, `skill`, or `mcp` filter. Use `mcp` to connect all
  the configured servers the agent's tool list reaches and fetch their catalogs.
- `source`: optional exact source. A configured MCP server name or normalized
  name connects only that server, when the list reaches it.
- `load`: stable catalog id such as `mcp:files__read_file`.

MCP server tools are model-facing as `<normalized_server>__<normalized_tool>`.
Their full remote schemas are absent until discovery connects the server and a
later `load` call loads that exact catalog id. The schema is emitted on the next
model call, never retroactively in the batch which loaded it.

A call to a tool that is in the catalog but not loaded returns an `ERROR` that
names the exact load call, such as `tool_discovery {"load":"native:shell"}`.

The canonical resource and prompt controls are:

- `mcp_resource_list(server)`
- `mcp_resource_templates(server)`
- `mcp_resource_read(server, uri)`
- `mcp_resource_subscribe(server, uri)`
- `mcp_resource_unsubscribe(server, uri)`
- `mcp_prompt_list(server)`
- `mcp_prompt_get(server, name, arguments?)`

Controls also load through `tool_discovery`, for example
`{"load":"mcp:mcp_resource_read"}`. Their `server` argument is the exact
configured server name returned by discovery; a server the agent's tool list
does not reach answers as one that was never connected. Server tools, controls, and loaded
schemas stay loaded across turns and when resuming the same session. Visibility
is recorded separately from messages, so compaction does not reset it. A new or
reset session starts unloaded. Restoration rechecks current agent/MCP policy and
reconnects only previously loaded remote-tool sources.

Calling an unloaded tool returns its exact discovery load instruction without
spending the execution retry budget. A load cannot authorize a sibling call in
the same response: load first, then call on the next model iteration. Request
trace headers and prompt events include `tool_names` for the published schema set.
