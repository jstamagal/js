# File tools, the read gate, held content, caps and spills

Code: `js/toolkit/fs.py` (read/write/remove/undo handlers), `fs_tools.py` (schemas), `reads.py` (ReadLedger), `patch.py`, `file_search.py`, `undo.py`, `notebook.py`, `file_bytes.py` (hash), `path_hints.py`, `js/held.py`, `js/result_caps.py`, `js/toolkit/results.py`. Contracts: `defaults/tool_descriptions/{read,write,patch,remove,undo,fs_search,notebook_edit}.md`.

## Settings (defaults from `defaults/jsrc`)

| Setting | Default | Effect |
|---|---|---|
| `READ_LINES_MAX` | 2000 | lines per read page |
| `READ_BYTES_MAX` | 262144 | largest whole-file read with no range |
| `FILE_BYTES_MAX` | 2000000 | above this, line ranges stream and record no read coverage |
| `TOOL_RESULT_INLINE_MAX` | 51200 | spill threshold |
| `TOOL_RESULT_MAX` | 262144 | hard clip per result |
| `PARALLEL_RESULTS_MAX` | 200000 | shared budget for one batch of parallel results |
| `TOOL_MEDIA_MAX` | 5242880 | largest image block |
| `FILE_REQUIRE_READ` | off | the read gate |
| `WRITE_REQUIRE_OVERWRITE` | off | when on, overwriting needs `overwrite=true` |
| `EDIT_READ_BYPASS_CHARACTERS` | 24 | an exact old_string this long needs no read |
| `EDIT_FUZZY` | on | quote/dash/whitespace-tolerant patch matching |
| `READ_DEDUPLICATE` / `SEARCH_DEDUPLICATE` | on | repeat-read stub / repeat-search marker |
| `HELD_WRITE_MIN` / `HELD_TTL` | 512 / 86400 | hold failed writes this big / for this long |
| `REMOVE_TRASH` / `TRASH_BYTES_MAX` | on / 512 MiB | remove trashes by default |
| `NOTEBOOK_REQUIRE_READ` / `NOTEBOOK_CLEAR_OUTPUTS` | on / on | notebook_edit gate; clear outputs on replace |

All of these are on `ToolContext`, so subagents inherit them. Change one for a session with `/set NAME value`, or in jsrc with `set NAME value`.

## read

Parameters: `file_path` (required), `start_line`, `end_line`, `show_line_numbers` (default true), `start_byte` and `end_byte`. It also accepts `path`; `line_start`/`line_end`; `offset`/`limit` (start line plus count); and `range` given as a dict, `"170-185"`, `"170:185"`, `[170,185]` or JSON text.

**Line pages**
- Output is `N|text`. Lines are returned whole, however long.
- An omitted `end_line` gives one page of `READ_LINES_MAX` lines, and a longer range is clamped to that.
- When more lines follow, the footer is `[T total lines; continue with {"file_path": …, "start_line": N}]`.

**Byte pages**
- A page is at most half of min(inline, max), which is 25600 bytes by default. The ends snap to UTF-8 character starts.
- Output is raw text with no prefixes. The footer is `[bytes S-E of SIZE; continue with {"file_path": …, "start_byte": E}]` or `…; end of file]`.
- Byte pages are for text files with few line breaks. On a binary file the result is `ERROR: byte ranges read text files; X is not text`.
- If you give both a line range and a byte range, the line range is read and the result says the byte range was not.

**Whole reads of big files are refused**, and the error names the ranged call to use instead:
`ERROR: file size (N bytes) exceeds READ_BYTES_MAX (262144) for a whole-file read. Read a range instead, e.g. {"file_path": …, "start_line": 1, "end_line": 2000} — ranged reads are not subject to this cap.`

**Other kinds of file**
- Images are detected by magic bytes. With vision on, the image itself is returned; without it, `VISUAL_FILE path mime=… size=…`.
- PDFs go through `pdftotext`.
- A notebook read without a range shows a cell view: a header line `PATH: notebook, N cells (…), hash H`, then `[cell N id=ID type]` blocks.
- Other binary files are refused.

**Repeat-read stub.** Re-reading a range that an earlier call delivered whole, and whose result is still in history, returns:
`Lines A-B are unchanged since read call <id> returned them (hash H); that result is current.`
Do not read again; the earlier result is current. Any write, patch or undo of the file clears the stub.

**A missing path** gives `ERROR: no such file: X` plus three lists of hints: the nearest existing directory, close names in it, and existing paths that end the same way.

**Skill offer.** The first read, write or patch of a file that matches a skill's `paths:` gets a one-time `<js-reminder>` offering that skill.

## The hash

`sha256(raw file bytes).hexdigest()[:16]` (`file_bytes.py`). It is printed as `(hash H)` in write, patch, undo and notebook results, in the empty-file and past-EOF read messages, in the notebook header and in the dedupe stub. An ordinary line page does not print it. Get it from a write result, or by computing it: `sha256sum f | cut -c1-16`.

## The read-before-write gate (`reads.py` `ReadLedger`)

**What counts as a read**
- Any `read` result: a line page, a byte page (when the file is at most `FILE_BYTES_MAX`), an image, a PDF, the notebook view, or the dedupe stub.
- Any successful write, patch, notebook_edit or undo of the file.
- Coverage is narrowed to what the model actually received. A read whose result was spilled covers only the preview, and a clipped byte read covers nothing.

**What each tool needs**

| Tool | Needs |
|---|---|
| `write` over an existing file | a read of the path whose hash matches the file now. **One page anywhere is enough.** |
| `write` with `expected_hash` | that hash equal to the current hash. **It replaces the read.** |
| `write` with `append=true` | nothing (any `expected_hash` given is still checked) |
| `write` to a new path | nothing |
| `patch` | the hash still matching, and every line an edit touches already shown. **Except:** an exact `old_string` of at least `EDIT_READ_BYPASS_CHARACTERS` (24) characters needs no read at all |
| `notebook_edit` | a read with a matching hash, unless `NOTEBOOK_REQUIRE_READ` is off |
| `pi_write`, `pi_edit` | nothing; the Pi tools have no gate |

**Persistence.** The ledger is saved to `<chat>/reads.json` as `{path: {hash, ranges, total, whole}}`, so it survives a restart and a resume. The cached file *content* (up to 64 MiB) is kept in memory only.

**Messages, exactly**
- Never read: `ERROR: You must read the file with the read tool before attempting to overwrite it.` For patch the action reads `edit it`; for notebook_edit it reads `replace a cell of it`.
- Lines not shown: `ERROR: You must read the target lines (9-12) before attempting to edit it.`
- Changed on disk since the read, content cached:
  ```
  ERROR: X changed on disk since it was read (hash OLD when read, NEW now); nothing was written. Diff from what you read to what is there now:
  --- X (as read)
  +++ X (now)
  …
  Retry to overwrite it against the current text.
  ```
  The diff counts as read, so **retry directly; do not re-read**. If the diff is larger than 25600 bytes, the message lists the changed line spans instead. For a write, a retry then overwrites them; for a patch, read those spans first.
- Changed, with no cached content (after a restart, or a non-UTF-8 file): `ERROR: X changed since it was read (hash OLD when read, NEW now); read it again before attempting to overwrite it.`
- `expected_hash` mismatch: `ERROR: X has hash CUR, not the expected EXP; nothing was written. Read it, then retry.`
- With `WRITE_REQUIRE_OVERWRITE` on: `ERROR: X already exists. To change part of it use patch; to replace it whole, read it first and pass overwrite=true.`

## write

Parameters: `file_path` (required), `content`, `overwrite`, `expected_hash`, `from_held` and `append`.
- It creates missing parent directories and keeps the existing file's line-ending style.
- Results: `wrote N bytes to X (hash H)` or `appended N bytes to X (hash H)`.
- After a write the whole file counts as read, so a `patch` can follow at once.

## Held content (`js/held.py`)

**When content is held.** A `write` carrying at least `HELD_WRITE_MIN` (512) bytes that fails with an ERROR keeps its content. So does one refused before it runs (broken JSON arguments, or `write` not on the surface). js appends:

```
Your content (601 bytes, 1 lines) is held at <home>/tmp/held/<session>-1-b.txt as held id h1. Do not write it again.
To finish: read the target with the read tool, then write {"file_path": "/…/b.txt", "from_held": "h1"}
```

**Finishing a held write**
- `{"file_path": …, "from_held": "h1"}` writes the held text, after a read if the message asked for one.
- If the call was cut off mid-content, the message shows how it ends. Finish with `{"from_held": "h1", "append": true, "content": "<the rest>"}`, which writes the held text plus the rest as the whole file.
- `content` with `from_held` but without `append` is an error.

**Where it lives and for how long**
- Files are under `<JS_HOME>/tmp/held/` (the jail's `~/.js/tmp/held` under `-C`), with mode 0600.
- A held file is deleted when written, when the js process exits, and after `HELD_TTL` seconds.
- After a successful write the id is gone: `ERROR: no held content h1 in this session`.

## patch

Parameters: `file_path`, `old_string`, `new_string` and `replace_all`, or `edits: [{old_string, new_string, replace_all}, …]`. Do not mix the two forms.

**Matching**
- `old_string` must be unique unless `replace_all` is set. Overlapping occurrences count separately.
- Line endings are normalized to the file's.
- With `EDIT_FUZZY` on and no exact hit, the match is retried ignoring trailing whitespace and with smart quotes, Unicode dashes and odd spaces read as ASCII. The file's own characters are kept wherever the edit did not change them, and the result says `old_string matched after normalising quotes, dashes and whitespace`.
- `edits` apply in order, in memory. If any edit fails, nothing is written and the error is prefixed `edit N:`.
- An edit whose old equals new is skipped. If every edit is like that, the result is a non-error `X unchanged: … nothing was written (hash H).`

**Results and errors**
- Success: `patched X (N replacements, hash H)` followed by a unified diff, cut at 4000 characters.
- No match: `ERROR: Could not find match for search text: '…'. Closest line is N: '…'. Anchor old_string on the file as it is now.` The tail is `Nothing similar is in the file; read it again.` when nothing is close.
- Ambiguous: `ERROR: Multiple matches found for search text: … Either provide a more specific search pattern or use replace_all.`
- The most common cause of a failed match is copying the `N|` line-number prefixes from `read` output into `old_string`. Strip them.

## remove and undo

**remove** takes `path` and `permanent` (default false).
- By default it trashes the path with `trash`, or `trash-put` if that is what is installed. A symlink is removed as a symlink.
- Above `TRASH_BYTES_MAX` it refuses unless `permanent=true`; confirm with the operator before passing that.
- If no trash command exists: `ERROR: trash command not found; pass permanent=true to delete without trash.`
- Results: `trashed X`, `removed X`.

**undo** takes `path` and restores the newest snapshot of it.
- write, patch, remove, notebook_edit, pi_write and pi_edit each take a snapshot before they change anything.
- A snapshot holds the file's bytes and mode, a directory tree, a symlink target, or the fact that the path did not exist.
- Snapshots live in the chat directory: copies under `<chat>/undo/<path relative to $HOME, or @/abs/path>/<HH.MM.SS>[-N]<ext>`, and an index in `<chat>/undo.jsonl` (`copy` and `drop` records, flocked). **Nothing is pruned.**
- Results: `restored X (hash H)`, `ERROR: no snapshot available for X`.

## fs_search

fs_search is **ripgrep only**. Parameters:
- `pattern` (required), `path`, `glob`
- `output_mode`: `files_with_matches` (the default), `content`, `count`, or `files`, which lists file names matching the glob in `pattern`
- `before_context`, `after_context`, `context_lines`
- `show_line_numbers`, `case_insensitive`, `file_type`
- `head_limit` (10000), `offset`, `multiline`

It also accepts the short forms `-A`, `-B`, `-C`, `-n`, `-i` and `type`.

**Behaviour**
- Dot paths are skipped unless the glob names one. Paths in `JAIL_HIDE` are always excluded.
- `file_type` cannot be combined with a positive glob; pass one filter.
- With more results than `head_limit`, the footer is `[more matches than head_limit=N; continue with offset=M]`. With none, `(no matches)`.
- Missing rg: `ERROR: rg (ripgrep) not found in tools/bin or PATH; run \`just install\` to provision it.`
- To list directories, use `shell` with `fd --type d`.

## notebook_edit

Parameters: `file_path`, `cell_id`, `new_source`, `cell_type` (code|markdown|raw) and `edit_mode` (replace|insert|delete).
- Cell ids come from the read cell view. Cells without one are given a synthetic `cell-N`, which is written into the file.
- Insert places the new cell after `cell_id`, or first when there is none.
- With `NOTEBOOK_CLEAR_OUTPUTS` on, a replace clears the cell's outputs.
- The write is atomic.
- Viewing cells records no line ranges, so a `patch` on the raw JSON needs a ranged read first.

## Result caps and spill files (`js/result_caps.py` `cap_result`, `results.py`)

**The pipeline for every tool result**
1. The text is made well-formed.
2. If it is larger than `TOOL_RESULT_INLINE_MAX`, it is **spilled**: the full text goes to `<chat>/tool-results/result-<sha256[:16]>.txt` (or `<JS_HOME>/tmp/tool-results/` when the run saves no chat), and the model receives a head of about 25600 bytes plus this notice:
   ```
   [result was 187782 bytes, over TOOL_RESULT_INLINE_MAX (51200); the full text is at /…/tool-results/result-….txt — read it on with range {"start_byte": 25600}, or by line with range {"start_line": 278}]
   ```
3. The result is clipped at `TOOL_RESULT_MAX` with `[truncated: TOOL_RESULT_MAX (N) reached]`.
4. Images larger than `TOOL_MEDIA_MAX` are dropped, with a notice.

**Parallel batches.** One batch of parallel results shares `PARALLEL_RESULTS_MAX`. The largest results are cut first, marked `[truncated: PARALLEL_RESULTS_MAX (N) reached]`.

**Tools with their own cap**
- `shell`: head and tail with a spill log (see shell-and-net.md).
- `kernel`: the middle of the output is cut, and the traceback and footer are kept.
- `patch`: the diff is cut at 4000 characters.
- `pi_read`/`pi_bash`: 2000 lines or 50 KB.

**Continuing after a spill.** Use `read` on the spill path with the exact range the notice names. Reading a spill file can itself spill into a new file. Read the original file further with `start_line`/`end_line` rather than following the chain of spills.

## Pi tools

`pi_read(path, offset, limit)`, `pi_write(path, content)` and `pi_edit(path, edits[{oldText,newText}])` are ports of Pi's tools (`js/toolkit/pi_files.py`).
- They have no read gate, no hash, no diff on change and no held content.
- They do take undo snapshots.
- `pi_edit` matches every edit against the *original* file. Each edit must be unique and must not overlap another.
