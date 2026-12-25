# Inline directives: the exact rules

`js/promptexpand.py` (`expand_prompt`) does the expansion; `js/persona.py`
(`expand_agent_text`, `_expand_spec`) decides what text goes through it, with
which variables and which environment. Everything below was checked against
that code and against a live run.

## The forms

| Form | Expands to | Notes |
|---|---|---|
| `%%NAME%%` | a js built-in variable (table below) | An unknown name stays literal, `%%` and all. |
| `{{NAME}}` | environment variable `NAME`; unset is `""` | Spaces inside are trimmed (`{{ HOME }}` works). Anything that is not an identifier (`{{not a name}}`) stays literal. |
| `!{SUB ARGS}` | output of subsystem `SUB` run on `ARGS` | `ARGS` runs to the first `}` that closes no brace opened inside it, so `${HOME}`, `${A:-${B}}` and `awk '{print $1}'` stay whole (two levels of nesting). |
| a fence opening with three backticks and `!SUB` | output of `SUB` run on the fence body | The fence must start a line (up to three spaces of indent, which is put back in front of the output). The closing fence must be on its own line. |

Subsystems (`_SUBSYSTEMS`; the name is case-insensitive, `!{SH ...}` works):

| Subsystem | Kind | Runs |
|---|---|---|
| `env` | read | `!{env NAME}`: the variable's value, `""` if unset. |
| `file` | read | `!{file PATH}`: the file's text, `~` expanded, trailing newline kept. A missing or unreadable file is `""` with no warning; a file that is not UTF-8 is a warning and `""`. |
| `sh`, `bash` | code | `sh -c BODY` / `bash -c BODY`. |
| `python`, `py` | code | The body written to a temp `.py` and run with js's own interpreter (`sys.executable`), not `python3` from PATH. |
| `node`, `js` | code | The body written to a temp `.js`, run with `node`. |
| `c` | code | The body compiled with `cc` in a temp directory, then the binary run. |

There is no `python3` subsystem: `!{python3 script.py}` is an unknown
subsystem and expands to nothing. Write `!{sh python3 script.py}` or
`!{python ...}`.

Code subsystems run when `INLINE_CODE` is on, which is the default.
`--im-a-pussy`, `set INLINE_CODE off` or `JS_INLINE_CODE=0` turn them off;
each code directive then expands to nothing with a warning. `env` and `file`
always run.

## Where expansion happens, and when

| Text | Expanded? | When |
|---|---|---|
| `*-prompt.md` / `*-env.md` (the system prompt) | yes | Once, when the run settles, before the first model call. Under `-C DIR` code runs in DIR: on the host, or inside the jail when the jail's tools can write the file it stands in. |
| `N-user.md` | yes, with `%%PROMPT%%` | When that exchange is reached: after every earlier exchange's model turn has finished and been saved. |
| `N-agent.md` | yes, no `%%PROMPT%%` | When reached, right after its user file. |
| `NN-benchmark.md` body | yes, no `%%PROMPT%%` (stays literal) | Per benchmark, just before it is sent, after the setup exchanges. |
| A subagent's prompt files and user files | yes, with the child's own session variables | When the worker starts; its `%%PROMPT%%` is empty (the task text is not a `-p` prompt). |
| `-p` text, piped stdin, REPL input | **no** | Never. Text a person types is not expanded. |
| A `task` call's task text | **no** | Sent verbatim (trimmed) as the worker's user message. |
| Tool results, model output | **no** | Never. |
| `--system-prompt TEXT`, `--append-system-prompt` | yes | With the system prompt. |
| A resumed chat's system prompt | sent as recorded | The model always gets the system prompt recorded when the chat began, or when another agent took it over (`/agent NAME`, `--agent OTHER`), which expands that agent's prompt. A `-p` resume does not expand the prompt files; a REPL resume expands them again (their code runs again) only to notice changes, which it reports to the model as a message. Startup exchanges never run again (the chat has messages). |

Expansion order inside one text is left to right, and every directive is
resolved independently: one that fails never affects the others.

## The single-pass rule (the injection guard)

A directive's output is never scanned again. If `!{sh cat notes.txt}` prints
`!{sh rm -rf ~}` or `%%JS_HOME%%`, that text reaches the model verbatim.
Consequences for design:

- One directive cannot build another. Generating a directive and expecting it
  to run does nothing; to compute a command, run it inside the same block.
- Output may freely contain directive syntax (documentation, code samples,
  model output read back from a file). It is inert.
- `%%PASS%%`, `%%LOOP%%`, `%%HALT%%` are an exception in effect only: they
  are not directives at all. They are read from the *expanded* text after
  expansion, so a block that prints one does control the run (see
  control-flow.md).
- `%%VAR%%` inside a code body is substituted *before* the code runs (it is
  part of building the directive, not a second pass). `{{VAR}}` inside a code
  body is not substituted: `!{sh echo {{HOME}}}` prints `{{HOME}}`. In code,
  use the language's own environment access (`$HOME`, `os.environ`).

## Escapes and literal text

| Written | Model sees |
|---|---|
| `\!{sh date}` | `!{sh date}` (one backslash removed, not run) |
| `\{{HOME}}` | `{{HOME}}` |
| `\%%JS_HOME%%` | `%%JS_HOME%%` |
| a backslash before a `!SUB` fence | the fence, unexpanded, minus the backslash (the only escape for a fence) |
| `` `!{sh date}` `` | `` `!{sh date}` `` (backticks kept) |
| `` `%%JS_HOME%%` `` and `` `path/%%JS_HOME%%/x` `` | literal: **every directive inside a one-line code span stays literal**, variables included |
| a lone backtick before a directive | the directive still expands |

The code-span rule is the most common mistake in hand-written prompts. A
path written as `` `%%CURRENT_PROJECT_ROOT%%/out/x.md` `` reaches the model
with the raw placeholder; models then create a directory literally named
`%%CURRENT_PROJECT_ROOT%%`. Put variables outside backticks (plain text,
bold, or a multi-line fenced block). A multi-line fence that is not a `!`
fence does expand what is inside it, because the code-span rule only covers
spans on one line.

A `!` fence whose body contains a line that starts (after at most three
spaces) with three backticks is refused, with the warning "fenced directive
body carries a ``` line; the closing fence is ambiguous, so the directive is
not run - indent the nested fence four spaces or split the directives". A
heredoc that has to contain a fence line indents it four spaces.

## Failure semantics

| What happened | Output | Warning (stderr) |
|---|---|---|
| exit 0 | stdout, trailing newlines stripped | none |
| non-zero exit **with** stdout | that stdout | `!{sh}: exited N. Its output was used` |
| non-zero exit, no stdout, with stderr | `""` | `Directive not expanded: !{sh}: exited N: <stderr>` |
| non-zero exit, nothing printed | `""` | `Directive not expanded: !{sh}: exited N. No stderr` |
| program missing (`node`, `cc`) | `""` | `Directive not expanded: !{node}: 'node' not found on PATH` |
| timeout (`INLINE_CODE_TIMEOUT`, 300 s; for `c`, the compile and the run each get it) | `""` | `Directive not expanded: !{sh}: timed out after 300s` |
| output over `SHELL_OUTPUT_MAX` | truncated output plus a truncation marker | none |
| unknown subsystem | `""` | `Unknown inline subsystem 'X'. Known: bash, c, env, file, js, node, py, python, sh` |
| code off (`--im-a-pussy`) | `""` | a line naming how to turn it back on |

stderr of a successful command is discarded. The run never aborts because a
directive failed: the prompt is simply missing that piece. Design for it
(below).

## Variables

`%%NAME%%` built-ins (`session_variables`):

| Variable | Value |
|---|---|
| `JS_HOME` | the js home (`--home`, else `$JS_HOME`, else `~/.js`) |
| `JS_WORK` | the chat's workspace, `<home>/home/<agent>/<chat>/`, created and recorded when the prompt is first expanded, so a resume gets the same one. An unsaved run (`-n`, a bench case) uses `<home>/home/<agent>/`, shared by every unsaved run of that agent. |
| `CURRENT_DIR` | the run's directory: DIR under `-C`, else where js started |
| `JAIL_DIR` | the jail root, DIR under `-C`; `""` with no jail. Stays DIR when a bench fresh dir moves `CURRENT_DIR` |
| `CURRENT_PROJECT` | the project's name: the last component of its root |
| `CURRENT_PROJECT_ROOT` | the project root: nearest `.git` (lifted out of submodules), or an isolation border, else the start directory |
| `CURRENT_AGENT_DIR` | the agent's prompt directory that loaded |
| `CURRENT_SESSION` | the chat's name as `--session` takes it, e.g. `prompt-2026-11-29-12-02`; for a subagent `prompt-.../agents/subagents__route__table-01` (contains `/`); `""` when unsaved |
| `CURRENT_SESSION_FULLPATH` | the chat's `session.jsonl`; `/dev/null` when unsaved |
| `CURRENT_SESSION_AGENT` | the agent id |
| `CURRENT_SESSION_MODEL` | the model id the run settled on |
| `PROMPT` | user files only: the run's `-p` text (empty in subagents and bench setup) |

Environment of code directives (`expand_agent_text` builds it from the
process environment): everything js has, plus `JS_HOME`, `JS_WORK`,
`JS_ROOT` (the js checkout, so `$JS_ROOT/tools/envctx.c` resolves),
`JS_SHELL` (the shell the shell tool uses, from `SHELL_PROGRAM`) and
`JS_SECRET_PATTERNS`. Code runs in the process's working directory (DIR
under `-C`; with `BENCH_FRESH_DIR` the bench directory). Interpreted and
compiled snippets are written to a temp directory under `<home>/tmp/` but
run in the working directory. Under `-C` the code of a file the jail's tools
can write (DIR's `AGENTS.md`, an agent directory in DIR) runs inside the jail,
with a jailed command's environment; `!{file}` there reads what the file tools
may. All other inline code runs on the host.

## Craft

### Let js compute anything that has one right answer

The model is for judgment; the shell is for facts. File counts, sizes,
dates, `git status`, the list of inputs, a parsed JSON field, whether a file
exists, the output of a test run: compute them inline and hand the model the
result. It is faster, free, exact, and it removes a tool round-trip per fact.

Leave to the model what needs reading comprehension or taste: choosing,
correcting, summarising, writing. Then check what it produced with code
again.

### Print tagged lines, and teach the tags in the system prompt

Make every block print `KEY value` lines (`FILES 6`, `ITEM nile`,
`RESULT nile PASS round=2`, `FAILED ...`, `HALTED ...`). The system prompt
says what each tag means and what to do on each. The block's output is then a
protocol the model can follow, not prose it has to interpret.

### Keep output tight

The output lands in the context on every turn after it. Print summaries,
not logs: send a tool's full output to a file and print its last lines on
failure (`tail -5`), cut long values (`cut -c1-200`), and print paths to big
artifacts (images, transcripts) for the model to open with `read` rather
than pasting them. `SHELL_OUTPUT_MAX` caps a block, but a capped block is
already a bad block.

### Fail into the prompt, not into stderr

A failing block expands to nothing, so the model never learns that it
failed. Catch failures yourself, print a tagged line that says what broke
and what to do, and `exit 0`:

```sh
halt() { echo "FAILED: $1"; echo "$1" > "$STATE/$KEY.halt"; exit 0; }
out=$(some-tool 2>&1) || halt "some-tool: $(echo "$out" | tail -3)"
```

In Python, wrap `main()` in `try/except Exception` and print
`FAILED: <type>: <message>`. A non-zero exit after printing still keeps the
output (with a warning), but an explicit tag is clearer to the model and to
the next block.

### Pass values to inline code as data

js substitutes built-ins before the interpreter parses the block. Paths,
chat names and prompt text can all contain shell or Python syntax. Use
`"$JS_WORK"` and `"$JS_HOME"` in shell and `os.environ` in Python. For
project-relative files, run from the project root and use relative paths.
Keep `%%PROMPT%%` in user-file prose. To pass arbitrary input into code,
use an environment variable or read a file.

### Make blocks idempotent

A block can run again: on a rerun of the agent, on a `%%LOOP%%` repeat, or
when the model reruns a step by hand. Skip work whose output exists (a
download, a transcription), and always rebuild derived outputs from the raw
input, never from a previous derived output. A step that applies corrections
starts from the saved raw transcript every time, so a rerun is safe.

### Pass state between blocks through files keyed by the chat

Each block is a separate process: shell variables die with it. Write what
the next block needs into `%%JS_WORK%%` (unique per saved chat) or into a
cache keyed by `%%CURRENT_SESSION%%`, and fall back to a fixed key when the
run is unsaved (`[ -n "$K" ] || K=nosession`). For a key that can come from
a subagent, replace `/` (`K=$(printf %s "$K" | tr / -)`).

### Mind the clock and the order

- A user file expands only when it is reached, so a later file's code sees
  what earlier turns wrote (files, the saved session). The system prompt
  expands before anything, so it can only describe the start state.
- One block has `INLINE_CODE_TIMEOUT` seconds (300 by default). Heavy
  orchestration in one block (many nested `js` runs) needs a larger value:
  `JS_INLINE_CODE_TIMEOUT=900 js -a ...`, or `set INLINE_CODE_TIMEOUT 900` in
  the project's `.js/jsrc`.
- A control word must be the last line of the expanded file, so put prose
  (including `%%PROMPT%%`) above the block that decides.

### Documenting directives inside a prompt

To show the syntax to a model without running it, escape with a backslash
or wrap it in a one-line code span. To show a fenced directive, escape the
fence with a backslash before the backticks.
