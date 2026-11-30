# Prompt Expansion

`js` expands a small set of directives in the assembled system prompt before it
reaches the model. This lets a prompt file pull in environment values, file
contents, built-in session values, and the output of commands and code
snippets.

Expansion happens at the persona-load chokepoint
(`js/persona.py:_expand_spec`), so it applies to the full assembled system
prompt: the `*-prompt.md` and `*-env.md` files in the agent's directory, the global
`JS.md` / `JS.local.md`, and the start directory's `AGENTS.md` /
`AGENTS.local.md`. User/agent message files and benchmarks expand separately
when reached. The implementation is `js/promptexpand.py`.

## Syntax

There are four forms.

### `%%NAME%%` — built-in variables

These values come from the current session, independently of environment
variables and of any filename convention:

| Variable | Value |
| --- | --- |
| `CURRENT_SESSION` | The chat's name under its project, e.g. `repl-2026-10-04-19-47`, or `repl-2026-10-04-19-47/agents/explore-01` for a subagent run. Empty when no session file is selected. |
| `CURRENT_SESSION_FULLPATH` | Absolute session JSONL path. `/dev/null` for runs without a session, and in a benchmark's system prompt and prompt, which are expanded as for a run without one. |
| `CURRENT_SESSION_AGENT` | Active agent id. |
| `CURRENT_SESSION_MODEL` | Effective model id, after agent and command-line model selection. |
| `JS_HOME` | Absolute home selected by `--home`, `JS_HOME` or `~/.js`; always set. |
| `JS_WORK` | The workspace js gives the agent in this chat, `<home>/home/<agent>/<chat>`, made when it is named; `<home>/home/<agent>` for a run that saves no chat. |
| `CURRENT_DIR` | Absolute directory the run works in: DIR under `-C`, else the directory js started in; under `--bench` with `BENCH_FRESH_DIR`, the new directory. Code directives run there. |
| `CURRENT_AGENT_DIR` | Absolute directory the active agent's prompt files were loaded from, so a prompt reaches a file kept beside it: `!{sh sh '%%CURRENT_AGENT_DIR%%/setup.sh'}`. |
| `CURRENT_PROJECT` | The project's name: the last component of `CURRENT_PROJECT_ROOT`, e.g. `monorepo`. |
| `CURRENT_PROJECT_ROOT` | Absolute directory used to group sessions for the project. Usually the Git root, even when a nested isolation border starts the setup chain farther down. Outside Git, it is the isolation root or the start directory. When the Git root is the user’s home directory, js uses the isolation border or the start directory. |
| `PROMPT` | In user message files only: the run's `-p` text (`-p -` reads it from stdin). Empty with no `-p`. A user file that names it takes the prompt, which is then not sent again after the exchanges. See [message files](technical-guide.md#message-files). |

```text
This is session %%CURRENT_SESSION%% using %%CURRENT_SESSION_MODEL%%.
!{sh grep -qw 'arr' '%%CURRENT_SESSION_FULLPATH%%' && echo 'ahoy' || echo 'are ye not a pirate matey'}
```

Built-ins expand directly in prompt text and inside inline or fenced subsystem
bodies before the subsystem runs. Quote path values in shell commands. Unknown
names stay literal. A backslash or a fully enclosing inline backtick span keeps
a variable literal, just as for the other directive forms. Substituted values
and subsystem output are never scanned again.

The same expansion is used for [user/agent message files and benchmarks](technical-guide.md#message-files).
Message files expand in conversation order, after preceding exchanges are saved;
benchmark bodies expand after their optional user/agent setup.

### `{{NAME}}` — environment shorthand

```text
Current user is {{USER}}, home is {{HOME}}.
```

`{{NAME}}` is replaced by the value of environment variable `NAME`. An unset
variable expands to the empty string (no error). Only valid identifier names
(`[A-Za-z_][A-Za-z0-9_]*`) are treated as placeholders; anything else, such as
`{{ a + b }}`, is left untouched as a literal.

This form is always on and needs no flag — it only reads the environment.

js exports these variables before it expands a prompt:

| Variable | Value |
| --- | --- |
| `JS_ROOT` | The directory holding js itself: the `js` package, `defaults/` and `tools/`. The stock agent runs `sh "$JS_ROOT/tools/envctx.c"`. |
| `JS_HOME` | The resolved profile home; available as `{{JS_HOME}}`, `%%JS_HOME%%` and `$JS_HOME` in shell commands. |
| `JS_WORK` | The chat's workspace (see above); also `$JS_WORK` in the shell tool's commands. |
| `JS_SHELL` | The shell the shell tool runs commands in (`SHELL_PROGRAM`, resolved on PATH). |
| `JS_SECRET_PATTERNS` | The secret-patterns file envctx's scrubber reads: `<home>/secret-patterns` when it exists, else `defaults/secret-patterns` in `JS_ROOT`. |

### `!{subsystem args}` — inline directive

```text
Repo HEAD: !{sh git rev-parse --short HEAD}
Project rules: !{file .js/rules.md}
```

The token immediately after `!` names the **subsystem**; the rest, up to the
closing `}`, is the body/arguments. The whole `!{...}` is replaced by the
subsystem's output. Braces that balance inside the arguments belong to them,
nested up to two deep, so `!{sh echo "${HOME:-none}"}` and
`!{sh awk '{print $1}' file}` work. Arguments with an unbalanced brace end at
the first `}`; use a fenced block for those.

### ` ```!subsystem ` — fenced block

For multi-line bodies, use a fenced block whose info string starts with `!`:

````text
```!python
import platform
print(platform.python_version())
```
````

The fence body is fed to the subsystem and the entire fence (including the
backticks) is replaced by the subsystem's output. A fenced `!` block wins over
the inline form when both could match.

## Subsystems

| Subsystem | Kind | What it does |
| --- | --- | --- |
| `env` | read-only | `!{env NAME}` → value of env var `NAME` (unset → empty). Same as `{{NAME}}`. |
| `file` | read-only | `!{file PATH}` → contents of `PATH` (`~` expanded). Missing/unreadable file → embeds nothing (no error). |
| `sh` | code | Run the body with `sh -c`, inject stdout. |
| `bash` | code | Run the body with `bash -c`, inject stdout. |
| `python` / `py` | code | Write the body to a temp `.py`, run with js's Python interpreter (`sys.executable`), inject stdout. |
| `node` / `js` | code | Write the body to a temp `.js`, run with `node`, inject stdout. |
| `c` | code | Write the body to a temp `.c`, compile with `cc`, run the binary, inject stdout. |

`env` and `file` are **always on** — they only read. The remaining subsystems
**execute code embedded in the prompt file**; they run by default (see below
for opting out).

Inline and fenced code directives insert stdout, with trailing newlines
stripped. For example, `!{sh echo 'no GPU found'; exit 1}` expands to
`no GPU found` and warns on stderr with exit code 1. A command such as
`grep` that exits 1 with no matches and no stdout expands to nothing and
warns. When a command exits nonzero with no stdout, the warning includes
any captured stderr.

A failed C compilation, missing interpreter or compiler, timeout, or unknown
subsystem also expands to nothing and emits a warning. Callers of
`expand_prompt` can pass `on_error="raise"` to raise on expansion failures.
The default per-directive timeout is 300 seconds. Set `INLINE_CODE_TIMEOUT`
or `JS_INLINE_CODE_TIMEOUT` to override it. `SHELL_OUTPUT_MAX` caps output.

## When and where directives run

- **Working directory.** Every code subsystem runs in the directory js was
  started from. `python`, `node` and `c` write the snippet (and compile it)
  in a temp dir under js's tmp dir, but the snippet itself runs in the
  invocation directory, so it sees the same paths `!{sh pwd}` does.
- **Environment.** Directives inherit js's environment, including the
  exported `JS_ROOT`, `JS_HOME`, `JS_WORK`, `JS_SHELL` and `JS_SECRET_PATTERNS`.
- **How often.** The system prompt is expanded each time js loads the agent:
  every js run, `--session` resumes included. A side effect in a prompt file
  (making a directory, writing a file, downloading something) happens again on
  every run, so keep it idempotent: create a fixed path if it is missing
  rather than a fresh temp dir. Message files and benchmark bodies expand once,
  when they are reached, so a `tempfile.mkdtemp()` work dir belongs there.

## Code execution is on by default

Code subsystems run by default (`INLINE_CODE`, default `on`).
Opting out:

```bash
js --im-a-pussy -p "..."               # this run only (sets JS_INLINE_CODE=0)
set INLINE_CODE off      # permanent, in jsrc
JS_INLINE_CODE=0 js -p "..."     # via environment
```

With code execution off, any `!{sh ...}`, `!{python ...}`, ` ```!c ` etc.
expands to nothing, with a warning on stderr; `{{VAR}}`, `!{env}`, and
`!{file}` still expand.

> **Security note.** By default `js` compiles and runs arbitrary code taken
> from your prompt files (the agent's `*-prompt.md` and `*-env.md`, and any stacked `AGENTS.md`).
> Treat a prompt directory as executable input: only add prompt dirs you wrote
> or fully trust, or run with `--im-a-pussy` / `INLINE_CODE off`.

## Keeping a directive literal

A prompt that documents the syntax to itself needs to show a directive without
running it. A backslash immediately before any form (`\!{sh ...}`, `\{{VAR}}`,
`` \``` ``!sub) emits it verbatim minus the escape backslash — the universal
escape, and the only one for fenced blocks. Directives inside a closed Markdown
backtick code span on one line stay literal, backticks and all. Matching delimiter runs may
contain several backticks, so a span can include examples with shorter backtick
runs inside it.

## Single-pass / injection safety

Expansion is a **single pass**. Each directive is resolved once and its output
is never re-scanned. If a command's stdout or a file's contents happen to
contain another `!{...}` or `{{...}}`, that text is injected literally and does
not trigger further expansion. A model response, a fetched document, or a file
read at runtime can never smuggle in a directive that runs — only the static
prompt text is ever expanded, and only once.
