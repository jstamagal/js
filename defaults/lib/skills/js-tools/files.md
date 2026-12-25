# File tools, files that changed, caps and spills

`read`, `write` and `edit` are Pi's (1.11.0): the names, parameters, texts and errors the model sees are Pi's own. The rules for the text are Rust, a library js loads at the first file call; js opens, checks and saves the files.

Code: `js/toolkit/fs.py` (the handlers), `fs_tools.py` (schemas, the path-skill offer), `pi_text.py` (calls the library), `rust/files/` (the library `js-files`), `pi_plain.py` (the same in Python, where the library is not there), `reads.py` (ReadLedger), `file_search.py`, `notebook.py`, `file_bytes.py`, `js/result_caps.py`, `js/toolkit/results.py`. Contracts: `defaults/etc/tool_descriptions/{read,write,edit,remove,fs_search}.md`.

## Settings (defaults from `defaults/settings.json`)

| Setting | Default | Effect |
|---|---|---|
| `READ_LINES_MAX` | 2000 | lines per page of a read |
| `FILE_BYTES_MAX` | 2000000 | a larger file is read in pages without being held, so js does not notice when it changes; also the most text taken from a PDF |
| `EDIT_FUZZY` | on | off: `edit` takes an exact match only |
| `EDIT_READ_BYPASS_CHARACTERS` | 24 | an edit whose old texts are all this long and exactly in the file goes through though the file changed since it was read |
| `NOTEBOOK_OUTPUT_LINES_MAX` | 10 | lines of each cell output a read of a notebook shows |
| `TOOL_RESULT_INLINE_MAX` | 51200 | spill threshold; a read's page is no larger |
| `TOOL_RESULT_MAX` | 262144 | hard clip per result; an MCP result past it spills |
| `PARALLEL_RESULTS_MAX` | 200000 | shared budget for one batch of parallel results; what it clips spills, a read becomes a shorter page |
| `TOOL_MEDIA_MAX` | 5242880 | largest image block |
| `SEARCH_DEDUPLICATE` | on | repeat-search marker |

All of these are on `ToolContext`, so subagents inherit them. Change one for a session with `/set NAME value`, or in `settings.json` (the `tools` tab's `files` and `results` sections).

## Paths

A path is relative to js's working directory; `~` is the home directory. The name is taken as written, a leading `@` included. When it names nothing, it is tried the way macOS saves screenshots (narrow no-break space before AM/PM, decomposed accents, a curly apostrophe).

## read

Parameters: `path` (required), `offset` (the first line, from 1), `limit` (how many lines). The result is the file's own text, without line numbers.

**A long file comes in pages** of at most `READ_LINES_MAX` lines and 50 KB, whole lines only. A page that is not the end of the file says so in lines of the file:
```
[Showing lines 1-1204 of 5000 (50.0KB limit). Use offset=1205 to continue.]
[3 more lines in file. Use offset=8 to continue.]
```
The `offset` it names goes on exactly there. A page is never cut again: a smaller `TOOL_RESULT_INLINE_MAX` or `TOOL_RESULT_MAX`, or many reads in one response sharing `PARALLEL_RESULTS_MAX`, make the page shorter and the `offset` it names smaller. No read result is spilled to a file.

A single line larger than a page is not shown; the result names a shell command that shows its start.

**Kinds of file** go by the bytes, not the name: a text file called `.png` or `.db` is text.
- Images (PNG, JPEG, GIF, WebP, BMP): with vision on the image itself is attached, made smaller when it is over the limits; without vision a line says it was left out.
- PDFs: their text (`pdftotext`), paged as a text file is.
- A notebook (`.ipynb`) read without `offset` and `limit` shows its cells and their outputs. With either it shows the raw JSON. The cells are the lines after the JSON's last, so a long notebook reads on at the `offset` each page names, also inside a long line, which then ends in `[...]`.
- A binary file (a NUL among its first 4100 bytes) is refused.
- Bytes that are not UTF-8 show as `�`. `edit` refuses such a file.

**Skill offer.** The first read, write or edit of a file that matches a skill's `paths:` gets a one-time `<js-reminder>` offering that skill.

## write

Parameters: `path` and `content`, both required. It creates or replaces the file and makes missing folders. A file that is there keeps its BOM and its line endings; a new one gets the content as given. The result is `Successfully wrote to PATH`.

## edit

Parameters: `path` and `edits`, a list of `{oldText, newText}`. Also accepted: the list as JSON text, a single object, and `oldText`/`newText` beside `path`.

**Matching**
- Every `oldText` is looked for in the original file, not in the result of the edit before it. It must be there once, and no two may overlap.
- With `EDIT_FUZZY` on, text that is not there exactly is looked for again with trailing whitespace ignored, NFKC forms (`ﬁ` as `fi`), and smart quotes, Unicode dashes and odd spaces read as ASCII. The lines such an edit touches are then written in that plain form; the others keep their bytes.
- The file's BOM and line endings stay. In a file of mixed endings, the lines an edit writes take the ending of the line it starts on.
- All edits apply, or nothing is written.

**Results and errors**
- Success: `Successfully replaced N block(s) in PATH.` The model gets that line; the screen, hooks, `--json-stream` and an editor also get the diff.
- `Could not find the exact text in PATH. The old text must match exactly including all whitespace and newlines.`, `Found N occurrences of the text in PATH. The text must be unique. Please provide more context to make it unique.`, `edits[I] and edits[J] overlap in PATH. …`, `No changes made to PATH. …`
- A file that is binary or not UTF-8 is refused: an edit would damage it.

## A file that changed since it was read (`reads.py` `ReadLedger`)

js keeps what each file held when the model last read or wrote it. A file the model never read may be written and edited: there is no read gate. `write` or `edit` of a file that holds something else now is refused once:
```
ERROR: X changed on disk since it was read; nothing was written. Diff from what you read to what is there now:
--- X (as read)
+++ X (now)
…
Retry if you still want to edit it.
```
With that the model has seen the file as it is, so the same call goes through when it is repeated. A read of some lines counts as seeing the change only when all the changed lines are in the result the model got, after every cap. A diff larger than half a page is replaced by the numbers of the changed lines. Without the earlier text (after a restart, or a file that is not UTF-8) the message says to read the file again; after a restart an `edit` goes through once some of the file has been read as it is now.

The hashes are saved in `<chat>/reads.json`, so this works after a restart and a resume. The files' text (up to 8 MiB) is kept in memory only, and a finished subagent's not at all. Compaction attaches the files of this ledger again.

## remove

**remove** takes `path` and deletes it: a file, a directory tree (`shutil.rmtree`), or a symlink as a symlink.
- There is no undo. The result is `removed X`.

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

## Result caps and spill files (`js/result_caps.py` `cap_result`, `results.py`)

**The pipeline for every tool result**
1. The text is made well-formed.
2. If it is larger than `TOOL_RESULT_INLINE_MAX`, it is **spilled**: the full text goes to `<chat>/tool-results/result-<sha256[:16]>.txt` (or `<JS_HOME>/tmp/tool-results/` when the run saves no chat), and the model receives a head of about 25600 bytes plus this notice:
   ```
   [result was 187782 bytes, over TOOL_RESULT_INLINE_MAX (51200); the full text is at /…/tool-results/result-….txt — read it on with offset=278]
   ```
   A result that is one line names a shell command, `tail -c +N PATH`, in place of the offset. A `read` is never spilled; it is a page.
3. The result is clipped at `TOOL_RESULT_MAX` with `[truncated: TOOL_RESULT_MAX (N) reached]`.
4. Images larger than `TOOL_MEDIA_MAX` are dropped, with a notice.

**Parallel batches.** One batch of parallel results shares `PARALLEL_RESULTS_MAX`. The largest results are cut first. A cut result is spilled whole to a tool-results file first, so it keeps a head and a notice naming the file (`over its share of PARALLEL_RESULTS_MAX`); a result already spilled keeps its notice. Nothing the cap takes is lost.

**MCP results.** An MCP tool's result past `TOOL_RESULT_MAX` has its text spilled the same way, its images kept beside the preview.

**Tools with their own cap**
- `shell`: head and tail with a spill log (see shell-and-net.md).
- `kernel`: what a cell printed is cut to its head and tail; the `IMAGE` lines and the footer are kept.
- `read` and `pi_bash`: 2000 lines or 50 KB.

**Continuing after a spill.** `read` the spill file with the `offset` the notice names, and go on at the offset each page names.
