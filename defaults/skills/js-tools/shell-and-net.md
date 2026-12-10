# Process, network and helper tools

## shell (`js/toolkit/shell.py`, `js/capped_process.py`)

**Parameters** (none is required):
- `command`
- `cwd`
- `timeout`: seconds to wait
- `action`: `run` (the default), `poll`, `wait` or `kill`
- `handle`
- `keep_ansi`
- `env`: an array of variable names to pass through when `PARANOID_MODE` is on (a no-op when off)
- `description`

**The shell program**
- The command runs as `[SHELL_PROGRAM, -o pipefail, -c, command]`. `SHELL_PROGRAM` defaults to `bash`.
- `-o pipefail` is added for bash and zsh while `SHELL_PIPEFAIL` is on, which is the default. zsh also gets `-o nonomatch`.
- Every call is a fresh process, so `cd`, `export` and venv activation do not carry over. Use `cwd`, absolute paths, and full paths to venv tools.

**Waits, handles and kills**
- `timeout` defaults to `SHELL_WAIT` (30 s). It is how long the call **blocks**, not a time limit on the command. There is no `SHELL_TIMEOUT`. A command still running when the wait ends is left running unless `SHELL_KILL_UNFINISHED` is on (it is off by default). The call returns:
  ```
  command still running after 30s (handle 7, pid 556336). It keeps running. Poll it with action="poll", handle="7" for new output, action="wait", handle="7", timeout=N to block for it, or action="kill", handle="7" to stop it.
  --- stdout so far ---
  …
  HANDLE 7 RUNNING
  ```
- `poll` returns at once. `wait` blocks for up to `timeout`. Both return only the output produced **since the last delivery**.
- `kill` kills every process in the job's session and reports `killed handle N after Xs`, or `handle N had already exited`.
- To limit how long a command runs, put the limit in the command itself: `timeout 600 make test`.
- Handle numbers come from one counter per js process, and the job table persists across turns. Jobs belong to their owner, so a subagent cannot see its parent's handles. With no `handle`, the call acts on your newest running job, or your newest job if none is running.
- The 5 most recent finished jobs are kept. Other errors: `ERROR: no shell job 9 to poll`, `ERROR: shell job N already finished and its result was returned; nothing left to poll`.
- ^C kills only the jobs a call is blocked on. Jobs that have already come back as handles keep running. Live jobs are killed when js exits.

**Result header.** A finished command's result starts with:
- `shell=<path>` and `exit=<rc>`
- an optional `note=…` and `description=…`
- an optional `environment=filtered …` line (only with `PARANOID_MODE on`)
- then `--- stdout ---` / `--- stderr ---`, or `(no output)`.

**Exit codes**
- A command killed by a signal shows a **negative** code: `exit=-9` after `action=kill`, `-15` for SIGTERM. A signal delivered to a child inside bash still shows as 128+N.
- rc 141 with `head`, `grep -q` or a similar early reader at the end of the pipeline gets `note=the output is complete: exit 141 is SIGPIPE, …`.
- An exit that `SHELL_ANSWER_EXITS` lists for the command that set it is an answer, not a failure: the result carries `answer=WORDS` and `note=PROGRAM exits N for this: an answer, not an error` (rg/grep 1 `no match`, diff/cmp/git diff 1 `files differ`, test/[/[[ 1, pgrep 1, which 1, getent 2, jq 1, git merge-base 1, systemctl is-active 3, ...; `set SHELL_ANSWER_EXITS.pytest.5 "no tests"` adds one). The command that set it is the rightmost on the last line that does not only pass its input on (`rg x | head` under pipefail is rg's exit); it counts only when nothing else could have set the exit (no `exit` or `set -e`, a command before it in an `&&` chain is `cd`, a pass-through or lists the same exit, and unless it is the whole script, stderr is empty). The row shows it in `COLOR_WARN` with `EXCHANGE_MARK_NO`; `--json-stream`'s `tool_result` has `outcome: "no"` and `answer`. Any other non-zero exit is an error, and `ok` is false for it.

**Output capture**
- Each stream is kept up to `SHELL_OUTPUT_MAX` (262144) as a head and a tail. The budget is then fitted to `TOOL_RESULT_INLINE_MAX` and split between stdout and stderr.
- If a stream is cut, its whole text is written to `<chat>/tool-results/shell-<job>-<8hex>-stdout.log` (or `-stderr.log`), or under `<JS_HOME>/tmp/tool-results/` when there is no chat. The marker names the file:
  `[truncated: TOOL_RESULT_INLINE_MAX (51200) reached; stdout bytes 25358-1263541 of 1288895 (1238183 bytes) are not shown; the whole stdout is at /…/shell-1-5cbadd1e-stdout.log — read it on with range {"start_byte": 25358}]`
- Read that file with `read` and a byte range. Piping through `head` to keep output short only loses information.
- ANSI sequences are stripped unless `keep_ansi` is set.

**The child's environment** (`shell_environment`)
- With `PARANOID_MODE off` (the default) the child gets **all** of js's environment, API keys and tokens included; `env` changes nothing. `JS_HOME` and `JS_WORK` (the chat's workspace `<home>/home/<agent>/<chat>/`) are set on top.
- With `PARANOID_MODE on` the child sees only these variables:
  - the names in `SHELL_ENV_KEEP` (`PATH HOME USER LANG LC_ALL TERM PWD SHELL BEADS_ACTOR`)
  - the names passed in `env`
  - `RUSTUP_HOME` and `CARGO_HOME`
  - `JS_HOME`
  - `JS_WORK`
- Then API keys are **not** visible unless passed by name. When a command references a `$NAME` that js has but the child does not, the result carries `environment=filtered unset=NAME …`.
- Under `-C`, `JAIL_ENV` applies on top with `PARANOID_MODE off`; with it on, `JAIL_ENV` adds nothing.
- With `SHELL_MANAGED_PATH` on (the default), `tools/bin` is put first on PATH.

**Other process facts**
- stdin is `/dev/null` and there is no tty, so prompts get end-of-file. Use `terminal_session` for interactive programs.
- Every kill is logged to `KILL_LOG_FILE`, which defaults to `<home>/var/log/kill.log`, with the pids, the command and the call chain.
- Under `js -C DIR` the command runs in bwrap:
  - DIR is writable. The rest of `/` is read-only: the whole host `/` (`JAIL_ROOT full`), or only `/usr`, `/bin`, `/sbin`, `/lib*`, `/etc`, `/opt`, `/nix`, `/proc`, a minimal `/dev`, the private `/tmp`, an empty `/home` and `/run/user` and the resolver file (`JAIL_ROOT system`, the stock default).
  - Homes are tmpfs, except `JAIL_BIND` entries and PATH directories.
  - `JAIL_HIDE` paths (`~/.js`, `~/.ssh`, …) are empty.
  - `/tmp` is private, and the network stays on.
  - Connecting to daemon sockets (docker, libvirt, …), to sockets in `JAIL_BIND` paths made outside the jail, or to host abstract sockets (X11) is refused, and so is `sudo`.
- The command text appears in bash's argv, so `pkill -f pattern` can match the calling shell itself. Bracket the first character (`'[l]lama-server'`), or find the pid with `pgrep -af` in one call and kill it in the next.

## pi_bash (`js/toolkit/pi_bash.py`)

- A synchronous port of Pi's bash tool. It takes `command` and an optional `timeout`; with no `timeout` it waits forever.
- stderr is merged into stdout and there is no pipefail. It uses the same environment builder as `shell`, plus the `PI_*` variables.
- There are no handles. A timeout kills the process tree.
- Output keeps the last 2000 lines or 50 KB, and the full text goes to `<chat>/tool-results/pi-bash-<hex>-stdout.log`.

## terminal_session and terminal_snapshot (`js/toolkit/terminal.py`)

**terminal_session** runs a program in a PTY (pexpect, rendered by pyte). It keeps only the rendered screen.

Parameters:
- `action`: `start|send|look|stop|list`
- `session` (default `main`)
- `command`, `keys`, `text`, `cwd`
- `wait_ms` (default 700, max 10000)
- `cols`/`rows`, at start only (defaults `TERMINAL_COLUMNS` 64 × `TERMINAL_ROWS` 36)

Behaviour:
- `start` runs `TERMINAL_SHELL_PROGRAM`, else `$SHELL`, as `-c command` with `TERM=xterm-256color`.
- Outside the jail it inherits **all** of js's environment (`TERMINAL_ENVIRONMENT_INHERIT` on; off keeps it to `SHELL_ENV_KEEP`), and `tools/bin` is not prepended. In the jail it gets all of it too with `PARANOID_MODE off`, and only `SHELL_ENV_KEEP` with it on (`JAIL_ENV` added only with it off); a session started under other jail settings or another `PARANOID_MODE` is stopped at its next call.
- `send` types `text` verbatim, then `keys`, a comma-separated list: `enter`, `tab`, `esc`, `up`, `ctrl-c`, `alt-x`, `f1`…`f12`, `comma`, ….
- The result is JSON: `session`, `lines`, `cursor`, `still_running`, `lines_changed` and `exit_status`.

**terminal_snapshot** takes `session`, `output_path` (`.png`) and `wait_ms`, and needs Pillow. It writes a PNG of the screen, by default `<chat>/probes/terminal/<session>-NN.png`, and returns it as an image when the model has vision.

## fetch (`js/toolkit/fetch.py`)

**Parameters:** `url` (http, https or `file://`), `raw`, `method` (default GET), `headers` (an object or a list of `"Name: value"` strings), `body`, `json_body` and `save`.

**HTML** is turned into text:
- `<script>` and `<style>` are dropped.
- Links become `[label](absolute href)`.
- Block ends become newlines.
- `raw=true` returns the source instead.

**Limits**
- The inline ceiling is 32 MiB: `ERROR: response exceeds 33554432 byte inline read limit; use save= to stream the full response to disk`. Text over the inline cap spills like any result.
- `FETCH_TIMEOUT` (15 s) bounds the whole unsaved request.

**`save=PATH`** streams the body to disk, through the managed `aria2c` when present (segmented, resumable) or else urllib. It is bounded by `DOWNLOAD_MAX` and `DOWNLOAD_TIMEOUT` (300 s). The result is `SAVED_RESPONSE path=… size=… content-type=…`.

**Other details**
- `file://` accepts only an empty host or localhost, and GET only. The path is checked like any tool path.
- fetch runs in-process, so `-C` confines its paths but not its network.

## browse (`js/toolkit/web_search.py`, obscura)

Reads a page the way a browser does, JavaScript included.

**Parameters:** `url`, `dump` and `screenshot`. `dump` is one of `markdown` (the default), `text`, `html`, `links`, `original`, `assets` or `cookies`.

**How it runs**
- obscura comes from `tools/bin/obscura`, or from PATH while `TOOL_BINARY_PATH_FALLBACK` is on.
- Each call runs obscura twice: a short probe that reads the HTTP status, then the render, which waits a fixed 5 s for the page to settle. `BROWSE_TIMEOUT` is 60 s.
- A status of 400 or above leads the result with `ERROR: HTTP 404 from <url>; the page below is the error response`.

**Screenshots.** With `screenshot=` the result is only `SCREENSHOT path=… size=…`. Call again without it for the text.

**Not jailed.** browse runs on the host with js's environment.

## browser_probe (`js/toolkit/browser.py`, Playwright Chromium)

**What it needs:** the `browser` extra and `just install-browser` (Chromium into `~/.cache/ms-playwright`). `BROWSER_FALLBACK_FILE` names a fallback Chrome. Chromium runs with `--use-angle=vulkan`.

**Parameters**
- `target`: a URL, or a local file or directory, served from 127.0.0.1
- `click`: a `>`-chain of regexes matched against visible button or link text
- `press` and `hold_ms`
- `settle_ms`
- viewport width and height
- `output_dir`

**Output**
- Frames go to `<chat>/probes/browser/probe-<stamp>-<hex>/NN-<label>.png`.
- The JSON report gives each frame's dimensions, dominant-colour share, unique colours and changed percentage, plus webgl, console errors and page errors.

## Web search (`js/toolkit/web_search.py`)

| Tool | Key | Parameters | No key |
|---|---|---|---|
| `exa_search` | `EXA_API_KEY` | `query`, `num` (8), `text_chars` (1500) | removed from surface |
| `tavily_search` | `TAVILY_API_KEY` | `query`, `max_results` (8) | removed |
| `serper_search` | `SERPER_API_KEY` | `query`, `num` (8) | removed |
| `docs_search` | `CONTEXT7_API_KEY` (optional) | `library`, `topic`, `tokens` (4000) | works unauthenticated |
| `grok_search` | `GROK_SEARCH_API_KEY`, else the `GROK_SEARCH_LOGIN` (`cpa`) login's key | `question`, `allowed_domains`/`excluded_domains` (≤5), `x_search` (true) | removed |

- `grok_search` posts to `<base>/v1/responses` of a CLIProxyAPI logged in to xAI (`GROK_SEARCH_BASE_URL`, else the login's base URL) with model `GROK_SEARCH_MODEL` and returns Grok's answer, cited URLs and search count. `GROK_SEARCH_TIMEOUT` (900 s) bounds the request. `js --login` warns (and saves) when a `cpa` login is not CLIProxyAPI.

- Keys are registered secret settings. Set them in the environment or in jsrc (`set EXA_API_KEY …`).
- Calling a removed tool gives `ERROR: exa_search needs EXA_API_KEY, which is not set, so it is not on this agent's tools.`
- `docs_search` only returns a library whose name matches as a whole word.

## lsp (`js/toolkit/lsp.py`)

**Parameters:** `operation` (`diagnostics|definition|references|hover`), `file_path`, `line` (1-based), and either `character` (1-based) or `symbol`.

**Servers.** `LSP_SERVERS` lists them by extension; the first match on PATH wins:
- basedpyright-langserver or pyright-langserver: `.py`/`.pyi`
- rust-analyzer: `.rs`
- gopls: `.go`
- typescript-language-server: ts/js family

**Lifecycle**
- One server per workspace root (marker file, else `.git`, else cwd) lives as long as the js process.
- Each call re-sends the file from disk, so call `diagnostics` after an edit.
- `LSP_TIMEOUT` is 30 s. The server is jailed under `-C`.

**Errors**
- `ERROR: no language server for .py files is on PATH (looked for basedpyright-langserver, pyright-langserver); install one or add an entry to LSP_SERVERS`
- When the server is still loading, results may come back empty; call again.

## jev (`js/toolkit/jev.py`)

Asks TypeSafe's judgment model (`JEV_MODEL`, default `jev-latest`, through `typesafe_sdk`) typed questions about a `state`, which is JSON or text.

**Question kinds**
- `noul`: yes/no, answered `noul 0.83`.
- `choice` with `options` (`name` or `name=desc`): `choice X conf=… | a=… b=…`.
- `score` with levels, lowest first: `score 1.40/3 conf=…`.

**Order check.** `check_order=true` asks each choice again with the options reversed and reports `order check: stable` or `FLIPPED: order-sensitive, do not trust`.

**Key.** It needs `TYPESAFE_API_KEY`, from the environment or jsrc. The tool stays on the surface without the key and answers `ERROR: TYPESAFE_API_KEY is not set`.

## Managed binaries (`js/tool_binaries.py`, `js/tool_releases.json`)

**What is pinned**
- From `tool_releases.json`: `rg`, `fd`, `bat` and `fzf`, static musl builds for Linux x86_64/aarch64 and Darwin arm64.
- Hard-coded in `tool_binaries.py`: `aria2c` and `obscura` (+ `obscura-worker`, x86_64 glibc ≥ 2.35).
- Each binary has an archive SHA-256 and an executable SHA-256, and a mismatch refuses the install.

**Where they go.** `<checkout>/tools/bin/`, which is gitignored (`/tools/bin/`). The archive cache is `tools/bin/.archives`.

**Installing**
- `just install` provisions them through `install-tool-binaries` (`python -m js.tool_binaries`) and writes a `# js tools PATH block` into `~/.bashrc`/`~/.zshrc`.
- `just sync` provisions them too.
- `just install-browser` installs Chromium for browser_probe.

**Resolving.** `resolve_binary(name)` tries `tools/bin` first, then PATH (while `TOOL_BINARY_PATH_FALLBACK` is on).

**Worktrees.** `TOOLS_DIR` is relative to the running checkout, so a worktree has an empty `tools/bin`. Tools are then found through the `~/js/tools/bin` entry already on PATH.

**Updating pins.** `just tools-outdated` checks them and `just tools-upgrade` re-pins them (`scripts/refresh_tool_releases.py`). These cover rg, fd, bat and fzf; aria2c and obscura are pinned by hand in `tool_binaries.py`.

## Hooks on tool calls (`js/hookexec.py`, `js/events.py`, `js/repl_hook_commands.py`)

**Syntax.** Write `on tool_call exec /path/to/guard` in jsrc, or type `/on …` in the REPL. A leading `^` (`on ^tool_call …`) runs the hook quietly.

**How it runs**
- The hook runs `HOOK_SHELL_PROGRAM`, else `$SHELL`, else `/bin/sh`, as `-c CMD`.
- It gets js's full environment plus `JS_EVENT=tool_call`.
- It runs **on the host, outside any jail**.

**Payload.** stdin receives:
```json
{"id": "c1", "name": "shell", "arguments": "{\"command\":\"ls\"}", "event": "tool_call"}
```
`arguments` is a JSON **string**, so decode it a second time.

**Exit status**

| Exit | Effect |
|---|---|
| 0 | The call runs. Any stdout is queued as a `<js-reminder>` for the next user message |
| 2 | Refused. The model sees the first non-blank stderr line (else stdout) as `ERROR: …`, or `ERROR: an on tool_call handler refused shell.` |
| 3 | Rewritten. stdout must be a JSON object of new arguments. It is checked against the schema and the bans, and history keeps the model's original arguments |
| other | A notice is printed and **the call still runs** |
| timeout (`EXEC_TIMEOUT`, 30 s) | Refused |

**Scope.** Handlers run in order, and each sees the previous rewrite. Kernel `tools.*` calls, subagents, `-p` runs and swarm members all go through `tool_call` handlers.

**Example guard:**
```python
#!/usr/bin/env python3
import json, sys
event = json.load(sys.stdin)
args = json.loads(event["arguments"] or "{}")
if event["name"] == "shell" and "git push --force" in args.get("command", ""):
    print("force-push is not allowed here", file=sys.stderr)
    sys.exit(2)
sys.exit(0)
```
