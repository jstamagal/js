# `--bench`: benchmark agents end to end

Code: `js/bench.py` (the whole mode: selectors, runs, resume), `js/command_line.py` (the flag),
`js/cli.py` (dispatch, implicit bench), `js/persona.py`
(`load_benchmarks`, `has_benchmarks`), `js/agent_messages.py` (the setup
exchange), `js/run_assembly.py` (settling model, tools and prompt),
`js/stats.py` (JSON/CSV), `js/headless.py` (`--json`), `js/session_store.py`
(`find_run`, run directories), `js/memory.py` (`record_bench_result`).

## What makes a benchmark agent

Any file directly in the agent directory whose stem is `benchmark` or ends
`-benchmark` / `_benchmark` (`01-benchmark.md`,
`02-unfinished-weather-benchmark.md`). Files run in filename order; the
stem is the case's `name`. A benchmark agent can also have prompt files, env
files, exchanges and an `agent.yaml` like any agent.

A case file may start with YAML frontmatter; only `max_tokens` is read
(the case's output cap; `null` or <= 0 means uncapped; `--max-out` beats
it). A file whose body is empty is skipped, but still makes the agent a
benchmark agent. No runnable case: `Agent 'X' has no NN-benchmark.md files.`
(exit 2).

## Running

```sh
js --bench AGENT                      # explicit
js -a AGENT                           # implicit: an agent with benchmark files runs them
js --bench benchmarks/web-art -m cpa/gpt-6.2-sol -r high --stats-json out.json
js --bench codebench:03..06           # benchmarks 03 to 06 of one agent
js --bench "benchmarks/*:01"           # the first benchmark of every agent in a bucket
js --bench "benchmarks/mix1:02..06,benchmarks/mix2:03..07" --bench codebench3
```

- `--bench` takes a SELECTOR and cannot be combined with `-a`, `--commit` or
  `--compact`:
  `--bench is its own mode. Name the agents as --bench SELECTOR, without --agent or a built-in mode.`
- `--session RUN` with `--bench` names an earlier run to finish (below);
  without it every run is new.
- Implicit bench wins even over `-p`; `--chat`, `--system-prompt`,
  `--system-prompt-file` or `--you-are` turn it off. `-p`, `-f` and stdin are
  not benchmark input. Selecting a session uses the normal prompt or REPL path.
  An explicit `--bench AGENT` starts a suite even when `JS_SESSION` is set.
- Used with it: `-m`, `-r`, `--max-out`, sampling flags, `-C DIR`, `--loop`
  (one suite is one count), `--json`/`--json-stream`, `-q`, `--stats-json`,
  `--stats-csv`, `--no-save`.

## Selectors

A selector is comma-separated items, each `AGENT[:PICK]`; `--bench` may be
repeated. Everything runs one after another in the order given, never in
parallel, with the same model and flags.

- AGENT: an agent id (`codebench3`, `benchmarks/web-art`; `:` is never part
  of an id) or a glob (`*`, `?`, `[...]`) matched against agent ids part by
  part between the `/`s, so `benchmarks/*` is every agent directly in the
  bucket, mixes included, in name order. Matched agents with no benchmark
  files are skipped; a glob that leaves none is an error. A named agent
  without benchmarks is an error.
- PICK: `NN` or `NN..MM`, inclusive, by the number the benchmark's file name
  starts with (`07-tiny-planetarium-benchmark.md` is 07; `7` and `07` are the
  same). `..` is the only range form: `03-06` is refused with the `03..06`
  spelling. A pick that matches no file names the agent and the numbers it
  has. An agent with two files of one number cannot be picked from.
- An item right after one of the same agent joins it: one setup exchange.
- Every item is resolved before anything runs, so a bad item costs nothing.

## Runs and resuming

A saved run is a directory in `<home>/var/sessions/<project>/`,
`bench-YYYY-MM-DD-HH-MM[-N]`, holding one chat per setup exchange
(`<agent>-setup`) and per benchmark (`<agent>-<file stem>`; `/` in the agent
is `__`; a benchmark named twice gets `-2`). Each chat ends with a
`bench_result:` mark holding its stats row.

A run that ends with a benchmark interrupted (Ctrl-C), failed (a provider
error, a crash) or never reached prints, on stderr:

```text
*** Resume: js --bench 'benchmarks/mix1:01' -m cpa/claude-haiku-5-5 --session bench-2026-12-02-22-40
```

It is the same command line with the run named. Running it:

- skips each benchmark whose last result is ok, reusing its row in the stats;
- continues each one that has a chat but no ok result from that chat: its
  saved history and system prompt, in the directory it worked in; when the
  history ends on an assistant message, a `bench-resume` reminder ("this
  benchmark was interrupted ... carry on") is the next user message;
- runs the rest fresh, in the run's `BENCH_FRESH_DIR` directory.

A continued benchmark's row has `resumed: true` (JSON and CSV) and its line
reads `NAME (resumed): ...`: its stats count only the calls after the
resume, so it is not a clean run. `--session` with a selector that names more
than the run had adds the new benchmarks to that run.

## What runs, in order

1. Model, tools and the system prompt source are resolved once. The system
   prompt expands separately for setup and for each case in its working
   directory, with its own session values. JS.md and AGENTS.md instruction
   files are never loaded: the system prompt is the agent's own
   `*-prompt.md`/`*-env.md` files only.
2. **The setup exchange**: the agent's `N-user.md`/`N-agent.md` files run
   once, exactly as at the start of any conversation (pairs fabricated,
   unpaired user files are live turns, `%%PROMPT%%` empty, control words
   end the setup early). When the agent has exchanges, the setup is saved
   as its own chat by default. In a saved setup chat, each exchange is
   recorded as it runs, so subsequent setup directives can read it through
   `%%CURRENT_SESSION_FULLPATH%%`.
3. For each case: a copy of the setup history, plus the case body expanded
   **now** (so `!{sh ...}` in a case runs per case, after setup), sent as one
   user message. The model runs a full turn with the agent's tools. Setup and
   cases each have a tool context with its own kernel lifetime.
   A case body whose expanded text ends in `%%HALT%%` (the last line) is
   not sent: no model call, its row is `ok: false` with an `error` naming
   HALT, and the remaining cases still run. Use it to refuse a case whose
   precondition is missing, e.g. `else echo "%%HALT%%"` when `%%JAIL_DIR%%`
   is empty. `%%PASS%%` and `%%LOOP%%` in a case body are not read.

Inline expansion and the shell tool use the same `JS_WORK` for each chat.
With `--no-save`, `%%CURRENT_SESSION%%` is empty, `%%CURRENT_SESSION_FULLPATH%%`
is `/dev/null`, and `JS_WORK` is the agent's `<home>/home/<agent>/`.
`%%PROMPT%%` in a case body stays literal.

Setup is how a benchmark gets a fixture: an inline block in a setup user
file or in the system prompt builds it, and its stdout is what the model is
told. A failing setup command only warns and expands to nothing; the cases
still run.

## Where each case works

`BENCH_FRESH_DIR` (default `off`): `off` runs everything in the run's
directory (DIR under `-C`); `run` makes `YYYY-MM-DDTHHMMSS-<agent>-<model>/`
there and runs setup and every case in it; `benchmark` also gives each case
its own `<case-stem>/` inside that. js changes into the directory, so inline
code, `%%CURRENT_DIR%%` and the tools see it; the `-C` jail stays DIR. This
separates files between cases; it is not a sandbox.

## What is saved

- Chats in the run's directory, `<home>/var/sessions/<project>/bench-YYYY-MM-DD-HH-MM[-N]/`:
  the setup (when there are exchanges) and one chat per case, named as above.
  Each case chat holds the setup messages, then its own turn; metadata
  records `"mode": "bench"`, the agent, model, command line and each chat's
  working directory. The session picker uses that directory when resuming.
  With `--no-save` the setup and cases stay in memory and `session` is null
  in the stats.
- `--stats-json PATH`: `{agent, model, provider, session, benchmarks: [...], setup: {...}}`;
  `agent` is the selector (repeated `--bench` comma-joined), `session` the
  run's directory name. Each case row: `name`, `agent`, `prompt` (expanded),
  `max_tokens`, `ok`, `error`, `tools` (names in call order), `resumed`,
  `session` (`bench-.../<chat>`), `calls`, `ttft_s`, `wall_s`,
  `stream_s`, `output_tokens`, `prompt_tokens`, `cached_tokens`,
  `tok_per_s` (from the first token to the last), `finish_reason`, and `directory` under `BENCH_FRESH_DIR`.
  `setup` has `name: "setup"`, `agent`, `ok`, `tools`, `session` and the same
  metrics; a run that set up several agents has a `setups` list instead.
- `--stats-csv PATH`: case rows only, columns
  `name,prompt,max_tokens,ok,calls,ttft_s,wall_s,stream_s,output_tokens,prompt_tokens,cached_tokens,tok_per_s,finish_reason,error,agent,resumed`.
- Without either stats flag, a pretty JSON payload is printed on stdout after
  the cases (with `--json`/`--json-stream`, the payload comes in their
  envelope instead).
- Relative stats paths resolve from the directory where the suite starts,
  including DIR under `-C`.

stderr shows per case `bench NAME: <first line of prompt>` and
`NAME: N tok  T tok/s  ttft Xms  wall Ys` (or `NAME: <error>`), and
`Stats: PATH`. NAME is `AGENT NAME` when the run has several agents, with
` (resumed)` for a continued case; a skipped case shows
`bench NAME: finished in <chat>, skipped`.

`ok` means the case ran without an exception. It says nothing about whether
the answer is right: judge the answers yourself (read the case chats, or run
a judge agent over them; the stats row's `session` names each chat).

Exit codes: 0 all cases ran; 1 setup failed, a case raised, or stats could
not be written; 2 usage, selector or load errors; 130 interrupted.

## Reading results

```sh
jq -r '.benchmarks[] | [.name, .ok, .output_tokens, .tok_per_s, .session] | @tsv' out.json
js --list-sessions --json | jq '.[] | select(.mode == "bench")'
less "$JS_HOME/var/sessions/<project>/<session>/session.txt"
```

`--list-sessions --json` records carry `name`, `folder`, `path`, `agent`,
`model`, `mode`, `cwd`, `user_turns`, `title`, `mtime`. To follow up on a case
chat, use `js -a AGENT --session bench-.../CHAT` or choose the chat in the
session picker; to finish a run, use its Resume line.

## Shape of a good benchmark agent

```text
codebench/
  01-prompt.md          what the model is and how to answer
  02-env.md             a fenced !sh block: environment facts, or fixture setup
  01-user.md            optional setup turn (fabricated with 01-agent.md, or live)
  01-agent.md
  agent.yaml            tools the cases may use; model and effort only if fixed
  01-<what>-benchmark.md
  02-<what>-benchmark.md   (frontmatter max_tokens where a case needs a cap)
```

Leave `model:` out when the point is to compare models, and pass `-m` per
run. Example 10 in examples.md is a complete, run benchmark agent.
