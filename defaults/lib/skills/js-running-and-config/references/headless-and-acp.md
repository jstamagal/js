# Headless js: `-p`, pipes, JSON, sessions, ACP

Everything here was checked against `js/cli.py`, `js/prompt_run.py`,
`js/headless.py`, `js/acp_agent.py`, `js/acp_turn.py` and live runs against an
OpenAI-compatible endpoint given with `-u`.

## How js picks its mode

`entry.main` → `cli._main`. First match wins:

1. `--home` stripped and the home selected.
2. `--acp` (first word not a command) → ACP server.
3. Startup: home skeleton made, an old-layout home refused, `tmp/` sweep.
4. First word a command (`auth generate init rotate cleanup schedule ...`) → that module.
5. First word `--login`/`--logout`/`--models-edit` (or `login`/`logout`/`models-edit`) → `js auth`
   with the rest of the line.
6. argparse and the refusals (glued short options, JSON combinations).
7. `--loop` → loop controller (re-runs js as children).
8. `_setup`: `-u` desugared, setting flags → `--extra`, bare `-s` → picker,
   `.env` loaded, `-C DIR` jail entered.
9. `--verify`, `--list-sessions`, `--last`/`--session-key`, `--login`/
   `--logout`/`--models-edit` after js options (→ `js auth`), `--list-agents|providers|logins|models`,
   `--refresh-model-catalog`.
10. `--bench`, `--compact`, `--commit`.
11. **Agent auto-bench**: the agent has `NN-benchmark.md` files → bench.
12. **Headless** when any of: `-p` given, `-f` given, **stdin is not a TTY**,
    or (TTY, no `-p`) the agent has `NN-user.md`/`NN-agent.md` exchanges and
    the session is fresh.
13. `--json`/`--json-stream` with nothing to run → exit 2.
14. REPL.

**A non-TTY stdin is headless even without `-p`.** cron, CI, `subprocess`
and agent shell tools (stdin `/dev/null`) never get a REPL; with nothing
piped they get `Prompt is empty.` and exit 2.

## The prompt

| Invocation | The user message |
|---|---|
| `js -p "TEXT"` | `TEXT` |
| `js -p` / `js -p -` | all of stdin |
| `echo BODY \| js -p "TEXT"` | `TEXT\n\nBODY` (stdin appended when not blank) |
| `echo BODY \| js` | `BODY` (chat kind `pipe-`) |
| `js -f a.py -f b.png` | the files, attached (text in a fenced block, images as media) |
| `cat x \| js -f - -p "look"` | `look` + stdin attached as `<stdin>` bytes |
| `js -p "see @notes.md"` | the text as given: `-p` never reads `@`; use `-f notes.md` |
| `js -f0 a.md -p1 "sum up" -f2 b.md` | numbered: each piece by its number, lowest first, ties in typed order; `-p` repeats; `-pN -` is stdin's text, `-fN -` its bytes; piped text no piece takes goes last; numbered and plain `-p`/`-f` do not mix |

- `-p TEXT` with a stdin pipe **reads stdin to EOF**. A parent that holds
  stdin open (`Popen(stdin=PIPE)` and never closes it) hangs js. Give
  `</dev/null`, or pass the prompt on stdin and close it.
- A `-p` prompt is sent as given: `@word` attaches nothing (js cannot tell a
  typed prompt from `"$(cat x)"` or a pipe), and directives do not run.
- `-f -` needs a `-p TEXT`; with `-p -` it is `stdin cannot be both the
  prompt and an attachment.` (exit 2).
- `-f` is refused only with `--compact` (`-f/--file works only
  with a prompt or a pipe`). `-f FILE` alone is a valid run.

## Sessions from a script

- **Name your own**: `js --session my-run-42 -p "…"` creates `my-run-42` the
  first time and resumes it after. Lookup: an absolute chat path; this
  project's `var/sessions/<project>/<NAME>/`; a pasted `<project>/<chat>`
  tail; this project, the start dir's folder, then every folder (ambiguous →
  refused). A typo silently starts a new empty chat.
- **Generated**: `<kind>-YYYY-MM-DD-HH-MM[-N]`, kind `prompt`, `pipe`,
  `repl`, `task`, `swarm`, `bench`. When js generated the name and stderr is
  not a terminal, stderr gets one machine line, even with `-q`:
  `{"js_session":{"agent":"defaultagent","session_id":"prompt-2026-11-29-11-53","path":"…/session.jsonl"}}`
- `--session-key KEY` → `derived-<sha256(agent, cwd, KEY)>`: stable per
  caller without picking names.
- `--last` / `-lp` open the chat a person typed in last, never one a script ran:
  a script that goes on with its own chat names it (`--session`, `--session-key`).
- A resumed session keeps the model and effort it last ran with unless the
  run names `-m`/`-r`: env, `--extra` and `-u` do not move it. It keeps its
  agent too; `--agent OTHER` hands it to OTHER, with OTHER's prompt and model.
- `JS_SESSION=NAME` in the environment acts like `--session NAME`.

## What goes where

- **stdout: only the final answer**, printed once at the end (Markdown
  rendered per `MARKDOWN`). With `--debug` the trace and the answer stream live
  to stdout instead.
- **stderr**: `js_session`, the model the run starts on and its effort, as
  `--model` or `-u` takes it (`*** cpa/claude-opus-5-6 · medium`; under
  `--debug` the `*** run host=… model=…` line instead, with per-call timing
  lines), tool lines, warnings, and the Continue line:
  `*** Continue: js -u openai+http://fake@127.0.0.1:18791/v1 -r medium --home /tmp/jsh-s --session prompt-2026-11-29-11-53`
  It holds `--agent` (when not the default), `--model`/`-u` (a role by its
  name, `default` and a role gone on to a fallback by the model), `-r`, the
  prompt-shaping switches, `-C` (a jailed run), `--home` (custom home),
  `--isolate`/`--no-isolate` and `--session`.
- `-q` removes the Continue line only. `-n` prints
  `*** -n: not saved, so this run cannot be resumed.` instead.
- Under `--json`/`--json-stream`, stdout is JSON only; everything else
  (even a `--debug` answer) goes to stderr.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Answered. |
| 1 | No answer, a provider/turn error, a stats file not written. |
| 2 | Usage or config error: bad flag, empty prompt, unknown agent, bad `-C`, session not found, `--last` with none, bad `--extra`. |
| 130 | ^C, **SIGTERM or SIGHUP** during a turn (so `timeout 60 js …` looks like ^C); the session is saved. js ends within 10 s, a tool that does not stop killed with all it started. SIGHUP does nothing under `nohup`. A SIGTERM before the turn starts gives 143. |
| 124 | `--cap` ran out: the run stopped as on ^C (turn and running subagents cancelled, session saved) and `*** --cap X ran out …` is the last line before the Continue line. The REPL exits 124 too. |
| 75 / 76 | `%%LOOP%%` / `%%HALT%%` control words (agent user files), returned raw only by a `--loop` child. |
| 143 | `js --acp` server or the REPL ended by SIGTERM. |

## `--json`: one object

```json
{"agent": "defaultagent", "model": "fake", "provider": "openai-completions",
 "turns": [{"name": "prompt", "prompt": "hi", "max_tokens": null, "ok": true, "error": null,
            "calls": 1, "ttft_s": 0.0176, "wall_s": 0.1422, "stream_s": 0.0185,
            "output_tokens": 2, "prompt_tokens": 5, "cached_tokens": 0,
            "tok_per_s": null, "finish_reason": "stop"}],
 "answer": "FAKE ANSWER", "session": "demo", "effort": "medium",
 "usage": {"calls": 1, "input_tokens": 5, "output_tokens": 2, "cache_read_tokens": 0,
           "cache_write_tokens": 0, "reasoning_tokens": 0, "cost": null, "unpriced_calls": 1, "partly_priced_calls": 0,
           "by_model": {"fake": {"calls": 1, "…": "same keys"}}},
 "ok": true, "exit_code": 0}
```

- `ok` and `exit_code` are always present. `session` is null under `-n`.
  `usage` is the whole session's totals; `null` in it is what no call's
  provider said (tokens) or no call has (`cost`).
- `stop_reason` appears **only when set**: `max_tokens`, `refusal`.
- **The error message is not in the object**; it is on stderr only. A run
  that fails before its result gives the short form
  `{"answer": "", "session": …, "provider": …, "model": …, "effort": …, "usage": …, "ok": false, "exit_code": 2}`.
  Use `--json-stream` when you need the reason.

## `--json-stream`: JSON Lines

One object per line, flushed per line, `type` written as the **last** key.
`start` is first and `end` is last, exactly once (a `%%LOOP%%` repeat opens a
new `start`).

| type | keys |
|---|---|
| `start` | `version` (2), `id`, `file`, `resumed`, `agent`, `model`, `provider`, `effort`, `cwd`, `usage`. A run that fails before it opens has only `version`. |
| `text` | `delta` |
| `reasoning` | `delta` (always sent, `DEBUG` or not) |
| `tool_call` | `id`, `name`, `arguments` (parsed JSON when valid, else the raw string) |
| `tool_result` | `id`, `name`, `result`, `ok`, `bytes`, `lines`, `summary` |
| `retry` | `attempt`, `attempts`, `delay`, `message` |
| `error` | `message` (no colour, no `***`), `retryable` |
| `end` | the `--json` object |
| `approval`, `steered` | ACP worker streams only (`id`, `call`; `count`) |

Argument parsing and early startup errors can exit with only stderr. Inside the JSON wrapper, a failure before the turn is still `start` → `error` → `end`. A non-zero
exit with no error event gets one built from the last message on stderr.

```bash
js -q --json-stream -p "list the TODOs in src/" </dev/null \
  | jq -rc 'select(.type=="tool_call") | [.name, (.arguments|tostring)] | @tsv'
```

## Listings

| Flag | Text | `--json` | `--json-stream` |
|---|---|---|---|
| `--list-agents` | one per line | optional: array of names | refused |
| `--list-models [TERM...]` | matching `provider/model` lines | optional: `{"models": [...]}` | refused |
| `--list-sessions` | refused | **required**: array newest first of `{agent, name, folder, path, mtime, size, user_turns, in_flight, archived, cwd, caller_key, job_id, model, mode, title}` | refused |
| `--list-providers` | refused | **required**: `[{"id","name","source"}]` | refused |
| `--list-logins` | refused | **required** (keys masked under `PARANOID_MODE`) | refused |
| `js auth list` | a table | one object per login (keys masked under `PARANOID_MODE`) | refused |
| `--verify [AGENT]` | errors on stderr | optional: `{"ok", "errors"}` | refused |

## `--loop` and `--lock`

- `--loop 10` / `--loop 45M` / `--loop 3H` / `--loop`: each repeat is a fresh
  `python -m js <argv minus --loop>` with `JS_LOOP_CHILD` set; piped stdin is
  read once and fed to every child. With no `-p`/stdin, a run that is not
  `js --bench` or `js --commit` gets a fresh-session snippet as the prompt. Its `LOOP_ATTEMPT` lines go
  to **stdout**, mixed with answers. Failure backoff:
  `LOOP_FAILURES_MAX` (5), `LOOP_BACKOFF_MAX` (8 s),
  `LOOP_ATTEMPTS_MULTIPLIER` (3).
- `--lock`: flock on `<home>/var/cache/agents/<agent>/run.lock`; busy → exit 2.

## Library use

js has no public Python API for "run a prompt". The supported seam for
another program is the command line with `--json`/`--json-stream`
(`scripts/run_js.py` beside this file is a tested driver). In-process
assembly exists (`js/run_assembly.py` turns config + agent + model into a
settled run; `js/prompt_run.py` runs it), but it binds process-wide state
(the home, the jail, live settings), so one process runs one js.

## ACP (`js --acp`)

- **Start**: `js --acp [--agent A] [--model P/M] [-u SPEC] [--home DIR] [-r WORD] [--extra K=V] [--preset P] [--tools L] [--isolate]`.
  It has no `-C`, `-p`, `-lp`, `-f`, `--session`, `--session-key`,
  `--last`, `-n`, `--json*`, `-q`, `--debug`, `--debug-file` or `--stats-*`. The
  options go to every turn.
- **Transport**: ACP v1 JSON-RPC over stdio, 4 MiB message limit; js's own
  stdout is moved to stderr while serving.
- **Methods**: `initialize`, `session/new`, `session/load`,
  `session/resume`, `session/fork` (at the end of the chat), `session/list`,
  `session/close`, `session/delete`,
  `session/set_config_option`, `session/prompt`, `session/cancel`. Not
  implemented: `authenticate`, `session/set_mode`.
- **List, load, delete** (`js/acp_sessions.py`): the list has ACP chats and
  REPL chats, 50 a page, titled by `/name` or their first line. `load`
  replays the whole chat. `delete` puts a file `acp-deleted` in the chat's
  directory, which takes it off this list only; a chat with no message is
  removed.
- **Commands** (`js/acp_commands.py`): `available_commands_update` after
  `session/new`, `load` and `resume` offers `compact`, `stats`, `name`, the command files
  and each skill as `$NAME`. The worker runs them; `$NAME` anywhere in a
  prompt's text blocks (not an embedded file's), `/skill NAME` and `/$NAME`
  load a skill. Other REPL commands answer
  that they are the REPL's; `/text` that is no command goes to the model.
- **Sessions**: `session/new` makes a uuid4 hex id and the chat
  `var/sessions/<project of cwd>/<id>/`. No shared or constant session name:
  each ACP session is its own chat. Any other chat's id is
  `<project>/<name>`, as a REPL name can be in two projects, and so is the id
  of a chat a js went on with in another project (`acp_sessions.id_of`). `cwd`
  must be an existing absolute dir, the chat's project or where it was last
  open.
- **A chat another js has open**: with a REPL in it the prompt runs in a
  read-only copy, as `-p` does, and `CHAT_READ_ONLY` comes first as text of the
  model's message. With a run in it, the prompt fails with `CHAT_OPEN_ELSEWHERE`,
  as it does either way for a client with `_meta.js`.
- **Each prompt is a fresh worker process**:
  `python -I -m js.acp_turn <options> --session=<name> --json-stream -p -` in
  the session's cwd. It ends itself when the server is gone. History carries over through the chat; in-memory shell
  and kernel handles do not. One prompt at a time per session (flock on
  `<chat>/model`); a second gets "already running".
- **Content**: text, base64 images (saved to `<chat>/attachments/`),
  embedded text resources, resource links. Client MCP servers (stdio, http)
  join `MCP_SERVERS` for the turn.
- **Updates** (`js/acp_updates.py`): `agent_message_chunk`,
  `agent_thought_chunk` (a `messageId` per reply), `tool_call` (with `kind`,
  `locations`, `rawInput`, an edit's diff), `tool_call_update`
  (in_progress with a command's output each second, then completed/failed;
  output ≤ 8192 chars, `rawOutput.exitCode` for a command), `usage_update`,
  `session_info_update` after `/name`. A subagent's calls are titled
  `[HANDLE] …`, and its `task` row stays open until it is done; a client that
  advertises `subagents` gets child sessions instead, and the `task` row refers
  to them. One that advertises `_meta.terminal_output` gets a command's output
  as a display terminal (`_meta.terminal_info`, `terminal_output`,
  `terminal_exit`) instead of text. `compaction_update`
  and `notice` (a retry) go to clients that advertise `session.compaction`
  and `session.notices`.
- **Permission**: every tool call goes through
  `session/request_permission` with `allow` (allow_once), `always`
  (allow_always: that tool, until the session ends) and `deny`
  (reject_once); any other answer refuses the call.
- **Cancel vs steer**: after a `session/cancel` the turn starts no model call
  and no tool (`acp_turn._Client`). Its subagents are paused, and a call one
  asks for is asked again after the steer. With no tool or subagent running it ends
  and the open prompt is then answered `stopReason: "cancelled"`; what the
  model had said stays in the chat. With one running, the prompt is answered
  at once and what runs goes on for `ACP_STEER_TIMEOUT` (stock 2 s). A
  `session/prompt` in that time **steers**: the text joins at the next tool
  boundary, and ends the wait for a command or a kernel cell, which runs on
  until the turn's worker ends, as its result says. A prompt js answers itself
  (`acp_commands.for_model`) ends no wait.
  No prompt in time (or `ACP_STEER_TIMEOUT 0`) → SIGTERM to the
  worker's group, SIGKILL after 1 s.
- **Options**: selects `model` (`configured` plus every cached
  `provider/model`), `effort` (category `thought_level`) and `agent` (kind
  chat). `configured` is what a new chat of the agent would have. The current
  value is what the next turn runs with, settled as a run settles it
  (`Agent._settled`): the client's choice, else what the chat ran on last,
  from a terminal too. The choices are JSON in `<chat>/model` and go to the
  turn as `--model`, `--reasoning` and `--agent`; `configured` chosen in a
  chat that has run goes as the default's own name, as a turn that names
  nothing goes on with the chat's. A chosen agent that is gone counts as not
  chosen. A turn that finds the chat on others than the client was told (a
  terminal changed it) sends `config_option_update` first. With `--model X` on
  the command line X is the only model; `-r`,
  `--agent` and `--bare` there take their option away. No modes.
- **js's own `_meta`**: a client that advertises `_meta.js: true` (`js web`
  does) gets and may send more; any other sees none of it.
  A `session/prompt` while a turn runs steers it with no cancel before it, and
  a `session/cancel` stops at once. A prompt that never got into the chat is
  answered with `refused`: in the error's `data.js`, or in the `_meta.js` of a
  `cancelled` answer. `session/list` takes
  `_meta.js.query`, in the words of `js session WORD...`, and marks a chat a
  js has open with `_meta.js.open`. An option `approval` (`ask`, `all`) holds
  from the next question on, until the session is loaded again. A model has
  `_meta.js.price`, dollars per million tokens in and out. Outputs come whole
  (up to 1 MiB). A subagent's `subagent_update` has `_meta.js` `state`
  (running, done, failed, stopped), `model` and `cost`, and its session gets
  `usage_update`. `session/load` says when each thing happened (`_meta.js.at`,
  epoch ms), tells the subagents too, ends with a `usage_update` (`size` 0 when
  the catalog has no window for the model), and shows a saved `write` as what
  it wrote, without the older text. A chat nothing was said in is removed when
  `js --acp` ends.
- **`js web`** (`js/web.py`): one `js --acp`, whose lines the server numbers,
  keeps (64 MiB) and streams to every tab (`POST /events`, resumed by
  `Last-Event-ID`); a tab's lines come by `POST /say`. The page is the client.
  Refused: a Host that is not this machine's name or number, a request that
  acts whose Origin is not that Host, a body over 4 MiB; not answered: another
  user of this machine, or with `--lan` an address that is not private.
- **Client setup** (T3 Code: Settings → Providers → Add provider → Local ACP
  command): executable = the absolute path of `command -v js`, then one
  argument per row: `--acp`, optionally `--agent=slim`, `--model=prov/model`,
  `--home=/abs/dir`.

## Telling which mode a running js is in

| Signal | Value |
|---|---|
| `JS_MODE` env | `headless` for `-p`, pipes, `-f` and exchanges; `repl` in the REPL and an ACP turn, whose user is there to answer. Unset for `js --commit`, `js --bench`, the ACP server process, listings. Inherited by tools. |
| envctx line | ` mode=<JS_MODE>` in the `user=… shell=… pkg=…` line when set; ` confined=DIR` under `-C`. |
| `JS_JAIL` | DIR under `-C`, in js's own env (the shell tool's env filter drops it). |
| `JS_NOENV=1` | env context skipped (`--no-env`, `--chat`, `--you-are`, `--system-prompt-file`). |
| `JS_LOOP_CHILD` | set for `--loop` children (js removes it at start): the file a run ending on LOOP writes its jail's root to, or `fresh`. |
| `JS_HOME`, `JS_WORK`, `JS_SHELL` | always set for prompts and tools. |
| session record | `session_metadata.mode` (`-p`, `pipe`, `repl`, `commit`, `bench`, `subagent`, `swarm`); `--list-sessions --json` shows it as `mode`. |

No `Config` field holds the mode.
