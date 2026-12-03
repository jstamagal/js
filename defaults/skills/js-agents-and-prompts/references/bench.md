# `--bench`: benchmark agents end to end

Code: `js/bench.py` (the whole mode), `js/command_line.py` (the flag),
`js/cli.py` (dispatch, implicit bench), `js/persona.py`
(`load_benchmarks`, `has_benchmarks`), `js/agent_messages.py` (the setup
exchange), `js/run_assembly.py` (settling model, tools and prompt),
`js/stats.py` (JSON/CSV), `js/headless.py` (`--json`).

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
```

- `--bench` takes the agent name (nested names work) and cannot be combined
  with `-a`, `--commit` or `--compact`:
  `--bench is its own mode. Name the agent as --bench AGENT, without --agent or a built-in mode.`
- Implicit bench wins even over `-p`; `--chat`, `--system-prompt`,
  `--system-prompt-file` or `--you-are` turn it off. `-p`, `-f` and stdin are
  not benchmark input. Selecting a session uses the normal prompt or REPL path.
  An explicit `--bench AGENT` starts a suite even when `JS_SESSION` is set.
- Used with it: `-m`, `-r`, `--max-out`, sampling flags, `-C DIR`, `--loop`
  (one suite is one count), `--json`/`--json-stream`, `-q`, `--stats-json`,
  `--stats-csv`, `--no-save`.

## What runs, in order

1. Model, tools and the system prompt source are resolved once. The system
   prompt expands separately for setup and for each case in its working
   directory, with its own session values.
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

- Chats in `<home>/var/sessions/<project>/`: the setup (when there are
  exchanges) and one chat per case, each claiming the next free
  `bench-YYYY-MM-DD-HH-MM[-N]` name.
  Each case chat holds the setup messages, then its own turn; metadata
  records `"mode": "bench"`, the agent, model, command line and each chat's
  working directory. The session picker uses that directory when resuming.
  With `--no-save` the setup and cases stay in memory and `session` is null
  in the stats.
- `--stats-json PATH`: `{agent, model, provider, benchmarks: [...], setup: {...}}`.
  Each case row: `name`, `prompt` (expanded), `max_tokens`, `ok`, `error`,
  `tools` (names in call order), `session`, `calls`, `ttft_s`, `wall_s`,
  `stream_s`, `output_tokens`, `prompt_tokens`, `cached_tokens`,
  `tok_per_s`, `finish_reason`, and `directory` under `BENCH_FRESH_DIR`.
  `setup` has `name: "setup"`, `ok`, `tools`, `session` and the same
  metrics.
- `--stats-csv PATH`: case rows only, columns
  `name,prompt,max_tokens,ok,calls,ttft_s,wall_s,stream_s,output_tokens,prompt_tokens,cached_tokens,tok_per_s,finish_reason,error`.
- Without either stats flag, a pretty JSON payload is printed on stdout after
  the cases (with `--json`/`--json-stream`, the payload comes in their
  envelope instead).
- Relative stats paths resolve from the directory where the suite starts,
  including DIR under `-C`.

stderr shows per case `bench NAME: <first line of prompt>` and
`NAME: N tok  T tok/s  ttft Xms  wall Ys` (or `NAME: <error>`), and
`Stats: PATH`.

`ok` means the case ran without an exception. It says nothing about whether
the answer is right: judge the answers yourself (read the case chats, or run
a judge agent over them; the stats row's `session` names each chat).

Exit codes: 0 all cases ran; 1 setup failed, a case raised, or stats could
not be written; 2 usage or load errors; 130 interrupted.

## Reading results

```sh
jq -r '.benchmarks[] | [.name, .ok, .output_tokens, .tok_per_s, .session] | @tsv' out.json
js --list-sessions --json | jq '.[] | select(.mode == "bench")'
less "$JS_HOME/var/sessions/<project>/<session>/session.txt"
```

`--list-sessions --json` records carry `name`, `folder`, `path`, `agent`,
`model`, `mode`, `cwd`, `user_turns`, `title`, `mtime`. To continue a case
chat, use `js -a AGENT --session NAME` or choose the chat in the session picker.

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
