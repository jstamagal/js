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
- The command runs as `[SHELL_PROGRAM, -l, -c, command]`: bash and zsh run as login shells, so the profile's PATH (ROCm, nix, pnpm) is there. zsh also gets `-o nonomatch`; other shells run with `-c` alone. `SHELL_PROGRAM` defaults to `bash`.
- With `SHELL_MANAGED_PATH` on, the command text is prefixed with `PATH=<tools/bin>:"$PATH";` so `tools/bin` stays first after the profile.
- A pipeline exits with its last stage, as in a terminal: `git log | head -5` is exit 0.
- Every call is a fresh process, so `cd`, `export` and venv activation do not carry over. Use `cwd`, absolute paths, and full paths to venv tools.

**Waits, handles and kills**
- `timeout` defaults to `SHELL_WAIT` (120 s). It is how long the call **blocks**, not a time limit on the command. There is no `SHELL_TIMEOUT`. A command still running when the wait ends is left running unless `SHELL_KILL_UNFINISHED` is on (it is off by default). The call returns its output so far and one line:
  ```
  [still running after 120s: handle 7, pid 556336. action="poll" or "wait" with handle="7" gets more, action="kill" stops it]
  ```
- `poll` returns at once. `wait` blocks for up to `timeout`. Both return only the output produced **since the last delivery**.
- `kill` kills every process in the job's session and opens its result with `killed handle N after Xs`, or `handle N had already exited`.
- To limit how long a command runs, put the limit in the command itself: `timeout 600 make test`.
- Handle numbers come from one counter per js process, and the job table persists across turns. Jobs belong to their owner, so a subagent cannot see its parent's handles. With no `handle`, the call acts on your newest running job, or your newest job if none is running.
- The 5 most recent finished jobs are kept. Other errors: `ERROR: no shell job 9 to poll`, `ERROR: shell job N already finished and its result was returned; nothing left to poll`.
- A message for the agent (a typed line, a `send`) ends the wait of `run` and `wait` early: the result opens with `A message came for you while you waited…` and the command runs on, even with `SHELL_KILL_UNFINISHED` on. The next calls of that batch wait 2 s at most. `tools.shell` in a kernel cell always waits for the command's end.
- ^C and Esc kill only the jobs a call is blocked on, and ^C those only a message cut short. Other jobs that have come back as handles keep running. Live jobs are killed when js exits; what a finished command left running, or moved to a session of its own (`setsid`), stays, under `-C` until js exits.

**The result.** A finished command's result is:
- an optional `killed handle …` line (after `action=kill`) and an optional `environment=filtered …` line (only with `PARANOID_MODE on`)
- the output, stderr merged into stdout in the order it was written
- one last line `[exit N, X.Xs]`: the exit and how long the command ran. A shell killed by a signal shows 128+N (`[exit 137, …]` after `action=kill`).
- The `description` parameter labels the row on the operator's screen; it is not echoed to the model.

**Answers of no.** An exit that `SHELL_ANSWER_EXITS` lists for the command that set it is an answer, not a failure (rg/grep 1 `no match`, diff/cmp/git diff 1 `files differ`, test/[/[[ 1, pgrep 1, which 1, getent 2, jq 1, git merge-base 1, systemctl is-active 3, ...; `set SHELL_ANSWER_EXITS.pytest.5 "no tests"` adds one). `js/toolkit/outcome.py` decides it from the call's command after the fact; the model sees only the exit. The command that set it is the rightmost on the last line (in a pipeline, the last stage); it counts only when nothing else could have set the exit (no `exit` or `set -e`, a command before it in an `&&` chain is `cd`, a pass-through or lists the same exit, and unless it is the whole script, the command printed nothing). The row shows it in `COLOR_WARN` with `EXCHANGE_MARK_NO`; `--json-stream`'s `tool_result` has `outcome: "no"` and `answer`. Any other non-zero exit is an error, and `ok` is false for it.

**Output capture**
- The output is kept up to `SHELL_OUTPUT_MAX` (262144) as a head and a tail. The budget is then fitted to `TOOL_RESULT_INLINE_MAX`.
- If it is cut, its whole text is written to `<chat>/tool-results/shell-<job>-<8hex>-stdout.log`, or under `<JS_HOME>/tmp/tool-results/` when there is no chat. The marker names the file:
  `[truncated at TOOL_RESULT_INLINE_MAX (51200): bytes 25358-1263541 of 1288895 are not shown; the whole output is in /…/shell-1-5cbadd1e-stdout.log]`
- `read` with a byte range reaches any part of that file.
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
- stdin is `/dev/null` and there is no tty, so prompts get end-of-file. Use `ptyd` for interactive programs.
- Every kill is logged to `KILL_LOG_FILE`, which defaults to `<home>/var/log/kill.log`, with the pids, the command and the call chain.
- Under `js -C DIR` the command runs in bwrap:
  - DIR is writable. The rest of `/` is read-only: the whole host `/` (`JAIL_ROOT full`), or only `/usr`, `/bin`, `/sbin`, `/lib*`, `/etc`, `/opt`, `/nix`, `/proc`, a minimal `/dev`, the private `/tmp`, an empty `/home` and `/run/user` and the resolver file (`JAIL_ROOT system`, the stock default).
  - Homes are tmpfs, except `JAIL_BIND` entries and PATH directories.
  - `JAIL_HIDE` paths (`~/.js`, `~/.ssh`, …) are empty.
  - `/tmp` is private, and the network stays on.
  - Connecting to daemon sockets (docker, libvirt, …), to sockets in `JAIL_BIND` paths made outside the jail, or to host abstract sockets (X11) is refused, and so is `sudo`.
- For an agent with `read_only: true` (the stock `look`) the command runs in bwrap with or without `-C`: every file is read-only, `TMPDIR` is a private `/dev/shm`, and there is no network, no process to signal and no unix socket made outside. It needs `bwrap` and Landlock ABI 9.
- The command text appears in bash's argv, so `pkill -f pattern` can match the calling shell itself. Bracket the first character (`'[l]lama-server'`), or find the pid with `pgrep -af` in one call and kill it in the next.

## pi_bash (`js/toolkit/pi_bash.py`)

- A synchronous port of Pi's bash tool. It takes `command` and an optional `timeout`; with no `timeout` it waits forever.
- stderr is merged into stdout and it runs `bash -c`, not a login shell. It uses the same environment builder as `shell`, plus the `PI_*` variables.
- There are no handles. A timeout kills the process tree.
- Output keeps the last 2000 lines or 50 KB, and the full text goes to `<chat>/tool-results/pi-bash-<hex>-stdout.log`.

## ptyd (`js/toolkit/terminal.py`)

**ptyd** runs a program in a PTY through `js-term` (`rust/term`), the engine of the program ptyd: Ghostty's VT core emulates the screen, the engine drains output between calls, answers terminal queries and records `session.cast`. js speaks JSON lines to one engine per session. Actions and arguments have the names of ptyd's own MCP tools.

| `action` | takes | does |
|---|---|---|
| `start` | `command`, `cwd`, `cols`, `rows`, `until`, `timeout_ms` | run it, wait, show the whole screen; a running session of the same name is stopped first |
| `do` | `actions`, `until`, `timeout_ms`, `view` (`diff`, `full`, `none`) | send the steps, wait, show what changed; without `actions` it only waits |
| `view` | `view` (`full`, `diff`, `scrollback` with `search`) | show the screen now |
| `screenshot` | `path` (`.png`) | draw the screen (no Pillow), returned as an image when the model has vision |
| `stop` | | end the program |
| `list` | | the running sessions |

- `session` defaults to `main`. An argument the action does not take is an error.
- `actions`: one field a step: `text`, `key`, `keys`, `paste`, `click`, `scroll`, `resize`, `signal`, `pause_ms`. Keys are encoded by Ghostty for the program's keyboard mode; an unknown key is an error and nothing is sent. `ctrl-i`, `ctrl-m` and `ctrl-[` go out as CSI u, as Ghostty sends them; `tab`, `enter` and `esc` are those keys.
- `until`: one of `text`, `regex` (both with `gone`), `exit`, `foreground`, `quiet_ms`; without it the call waits until the program settles.
- `timeout_ms`: the most a wait takes, default 10000, max 120000. ^C, Esc and a message for the agent leave the wait at once; the program goes on, and the next call waits for the one that was left to end.
- `cols` and `rows` default to `TERMINAL_COLUMNS` 64 and `TERMINAL_ROWS` 36.
- `start` runs `TERMINAL_SHELL_PROGRAM`, else `$SHELL`, as `-c command` with `TERM=xterm-256color`.
- Outside the jail it inherits **all** of js's environment (`TERMINAL_ENVIRONMENT_INHERIT` on; off keeps it to `SHELL_ENV_KEEP`), and `tools/bin` is not prepended. In the jail it gets all of it too with `PARANOID_MODE off`, and only `SHELL_ENV_KEEP` with it on (`JAIL_ENV` added only with it off); a session started under other jail settings or another `PARANOID_MODE` is stopped at its next call.
- The result is text: a status line (`[name] fg PROGRAM (pid N) · COLSxROWS · cursor R,C · modes · why the wait ended`), numbered rows, `highlights` and `styles`.
- The recording, the engine's log and the screenshots (`screen-NNN.png`) of a session are in `<chat>/probes/terminal/<session>-*/`; a run that saves no chat has them in `var/lib/probes/terminal/`, under `-C` in the jail's private directory. The jail shows them read-only.
- **The end of a session.** `js-term` ends the program (SIGHUP, and SIGKILL 0.3 s later, to its process group and the foreground one) when its stdin closes: `stop`, `/cancel NAME`, `/new`, the end of a subagent's turn and the end of js all do that. What it left in the background with `nohup` or `setsid`, and a daemon, goes on, except under `-C`. Sessions outlive a `/compact`; they do not outlive js, so a resumed chat has none, and under `-p` and `js acp`, where each prompt is a js of its own, they end with the answer.
- A missing engine is an error naming `just install`.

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

**`save=PATH`** streams the body to disk: 2 MiB or more through the managed `aria2c` when present (segmented, resumable; under `-C` by way of js's own `~/.js/tmp`), otherwise urllib. It is bounded by `DOWNLOAD_MAX` and `DOWNLOAD_TIMEOUT` (300 s). The result is `SAVED_RESPONSE path=… size=… content-type=…`.

**Other details**
- `file://` accepts only an empty host or localhost, and GET only. The path is checked like any tool path.
- A redirect to another server leaves the credential headers behind (auth, cookie, token, key, secret or credential in the name).
- Text is recognised by media type, or by its bytes when the type does not say.
- A failure is one line: `ERROR: HTTP 403 Forbidden: the server refuses this request; browse, which is a browser, may get it. The page says: …`, `ERROR: timed out: HOST sent no answer in 15 s (FETCH_TIMEOUT); with save= it gets 300 s`, `ERROR: no such host: HOST`. Under it only an API's own body; `raw=true` gives an error page whole. The words are `_STATUS_MEANS`, `_timeout_text` and `_connection_text`.
- A 403 page is asked for once more with `HTTP_USER_AGENT` in a browser's form (`_answer`): web firewalls refuse any other. Cloudflare's check (`cf-mitigated`) refuses that and `browse` too.
- fetch runs in-process, so `-C` confines its paths but not its network.

## browse (`js/toolkit/web_search.py`, obscura)

Reads a page the way a browser does, JavaScript included.

**Parameters:** `url`, `dump` and `screenshot`. `dump` is one of `markdown` (the default), `text`, `html`, `links`, `original`, `assets` or `cookies`.

**How it runs**
- obscura comes from `tools/bin/obscura`, or from PATH while `TOOL_BINARY_PATH_FALLBACK` is on.
- Each call runs obscura twice: a short probe that reads the HTTP status, then the render, which waits a fixed 5 s for the page to settle. `BROWSE_TIMEOUT` is 60 s.
- A status of 400 or above leads the result with `ERROR: HTTP 404 from <url>; the page below is the error response`.

**Screenshots.** With `screenshot=` the result is only `SCREENSHOT path=… size=…`. Call again without it for the text.

**Under `js -C`** its browser runs in the jail.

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
| `serper_search` | `SERPER_API_KEY` | `query`, `num` (8) | removed from surface |
| `context7` | `CONTEXT7_API_KEY` (optional) | `library`, `topic`, `tokens` (4000) | works unauthenticated |
| `grok_search` | the key of a login that lists its model | `question`, `allowed_domains`/`excluded_domains` (≤5), `x_search` (true) | removed |

- `grok_search` posts to `<base>/v1/responses` of a login that lists `GROK_SEARCH_MODEL` (`grok-4.7` in stock, so the tool is there with nothing set; a model or a role; empty or `null` turns it off; xAI's own API only for one written `xai/MODEL`, never as a fallback or for `XAI_API_KEY` alone) and returns Grok's answer, cited URLs and search count. The logins are asked for their lists once per process, beside the start (`GrokLookup`); the first turn waits for that, 2 s at most, only when a login still silent has such a model in its cached list, listed one when it last answered (`var/cache/grok-logins`) or is named by the setting. Listed nowhere: no tool, and the REPL banner says `grok_search disabled: no login lists ...`. An answer without a search is an ERROR; a failed request names the proxy, the Grok login on it or the model. `GROK_SEARCH_TIMEOUT` (900 s) bounds the call.

- Keys are registered secret settings. Set them in the environment or in `settings.json` (the `tools` tab's `services` section).
- Calling a removed tool gives `ERROR: serper_search needs SERPER_API_KEY, which is not set, so it is not on this agent's tools.`
- `context7` only returns a library whose name matches as a whole word.

## jev (`js/toolkit/jev.py`)

Asks TypeSafe's judgment model (`JEV_MODEL`, unset: the SDK's own default, through `typesafe_sdk`) typed questions about a `state`, which is JSON or text.

**Question kinds**
- `noul`: yes/no, answered `noul 0.83`.
- `choice` with `options` (`name` or `name=desc`): `choice X conf=… | a=… b=…`.
- `score` with levels, lowest first: `score 1.40/3 conf=…`.

**Order check.** `check_order=true` asks each choice again with the options reversed and reports `order check: stable` or `FLIPPED: order-sensitive, do not trust`.

**Key.** It needs `TYPESAFE_API_KEY`, from the environment or `settings.json`. The tool stays on the surface without the key and answers `ERROR: TYPESAFE_API_KEY is not set`.

## Managed binaries (`js/tool_binaries.py`)

**What and where.** `install.sh` installs the latest releases through eget into `~/js/tools/bin` (gitignored): `rg`, `fd`, `bat`, `fzf`, `ast-grep`, `aria2c`, `obscura` (+ `obscura-worker`), `uv`, `just`, `nvim`; `go` and `node` come from `eget sdk`. eget's config is `~/js/tools/eget/eget.toml`, written by install.sh.

**Updating.** `just install --update` (or `just tools-update`) refreshes every tool to its latest release. The list is `defaults/etc/tools/`; its README says how to add one.

**Resolving.** `resolve_binary(name)` tries `tools/bin` first, then PATH (while `TOOL_BINARY_PATH_FALLBACK` is on).

**Worktrees.** `TOOLS_DIR` is relative to the running checkout, so a worktree without its own `tools/bin` finds the tools through the `~/js/tools/bin` entry on PATH.

## Hooks on tool calls (`js/hookexec.py`, `js/events.py`, `js/repl_hook_commands.py`)

**Syntax.** Write `on tool_call exec /path/to/guard` in jsrc, or type `/on …` in the REPL. A leading `^` (`on ^tool_call …`) also keeps the call's row off the screen; a refused or failed call still shows.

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
