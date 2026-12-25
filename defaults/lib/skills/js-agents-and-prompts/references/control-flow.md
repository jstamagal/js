# Control flow: every mechanism, and how to build with them

js has no workflow language. Control flow is built from a small set of
mechanisms that compose: numbered user/agent files run in order, inline code
expands when each file is reached, control words end or skip steps, the loop
controller repeats whole runs, nested `js` processes act as function calls,
and the `task` tool lets a model run other agents, in the foreground or as
background handles. This file gives each one's exact semantics, then the
patterns that work, then the mistakes.

## 1. Exchange files: a script of turns

Files in an agent directory whose stem is `[N-]user` or `[N-]agent`
(`N` any width, `-` or `_`, e.g. `01-user.md`, `2_agent.md`, `user.md` is
number 0) are *exchanges*, run in numeric order when a conversation starts
fresh (`persona._load_exchanges`, `agent_messages.initialize`):

| Files at number N | What happens |
|---|---|
| `N-user.md` and `N-agent.md` | both recorded as history (a fabricated turn); no model call |
| `N-user.md` alone | sent as a user message and the model runs a real turn (tools and all) |
| `N-agent.md` alone | recorded as an assistant message; no model call |
| two files for one role and number | load error naming the file |

- Each file is expanded when it is reached, so its inline code sees what the
  turns before it left: files the model wrote, and the saved chat at
  `%%CURRENT_SESSION_FULLPATH%%` (every message is saved before the next file
  expands).
- Exchanges run only for a conversation with no messages. A resumed chat
  skips them; resuming without `-p` opens the REPL.
- They run in: `-p` runs, a run with no `-p` (an agent with exchanges and no
  `-p`, no stdin, no session: the exchanges *are* the prompt; js prints the
  last answer and exits), the REPL's first turn, every `task` worker before
  its task text, and `js --bench` setup (once, before the cases).
- The `-p` text is sent as one more turn after the last exchange, unless a
  user file that was sent carried it (`agent_messages.takes_prompt`):
  `%%PROMPT%%` stands in the file's prose, or in its inline code and what the
  code printed holds the text, not as a piece of a longer word. A command that
  only tests, counts or reformats the text does not take it, so it is sent
  after. A run that attaches files (`-f`, `@path`) always sends the last turn:
  they ride on it. Behind a backslash, in a code span, or in a file that ends
  in a control word, `%%PROMPT%%` does not count.

Fabricated pairs are the strongest way to set an output format or a persona's
voice: the model sees itself having answered that way already (example 2).

## 2. Control words

`agent_messages.control_word`: after a user file is expanded, if its **last
line**, stripped, is exactly `%%PASS%%`, `%%LOOP%%` or `%%HALT%%`, the file is
a control step. Nothing of it is sent, its agent file is not recorded, and
stderr shows `user file N: WORD`. The word can be written in the file or
printed by its inline code; since control words are not directives, single
pass does not stop a printed one from working.

| Word | Effect on the exchanges |
|---|---|
| `%%PASS%%` | skip this step, go on to the next exchange |
| `%%LOOP%%` | stop the exchanges here; ask for a fresh run |
| `%%HALT%%` | stop the exchanges here; ask for no more runs |

What LOOP and HALT do beyond that depends on where the exchanges run:

| Context | `%%LOOP%%` | `%%HALT%%` |
|---|---|---|
| `-p` / one-shot, started by hand | exit 75 internally: js starts the same command again as a fresh process and session, and keeps doing so while each run ends on LOOP; the repeat that ends 0 or HALT stops it; failing repeats are retried as in a timed loop | the run ends, exit 0; the `-p` turn is not sent |
| a run under `--loop` | exit 75: counted as a completed run, the loop goes on | exit 76: the loop stops, exit 0 |
| REPL startup | ends the exchanges; the REPL stays open | same |
| `task` worker | ends the exchanges; the task text is still sent | same |
| `js --bench` setup | ends the setup; the cases run with what setup recorded | same |
| `js --bench` case body | not read | the case is not sent (no model call), its row is `ok: false`; the other cases run |
| ACP turn | the turn ends and succeeds; nothing repeats | same |

A LOOP repeat drops `--session`, `--session-key` and `JS_SESSION` (it would
otherwise resume the chat and skip the exchanges) and replays whatever the
first run read on stdin. A hand-started LOOP has **no limit**: keep a counter
in a file and HALT on it (example 4), or run under `--loop N`.

Because the word must be the last line, any prose in that file (including
`%%PROMPT%%`) goes above the deciding block.

## 3. The loop controller: `--loop`

`js ... --loop N`, `--loop 30m`, `--loop 3h` (either case), bare `--loop`
(unbounded) repeat the whole invocation as fresh child processes
(`js/loop_controller.py`):

- `N` counts children that ended 0 or 75. A counted loop stops at the first
  other failure and gives up after `N * LOOP_ATTEMPTS_MULTIPLIER` (3) attempts.
- Timed and unbounded loops retry a failing child with backoff 1, 2, 4 s up
  to `LOOP_BACKOFF_MAX` (8) and stop after `LOOP_FAILURES_MAX` (5)
  consecutive failures. Time is checked between runs; a running child is not
  cut off.
- A child ending 76 (HALT) ends the loop with exit 0; 130 (Ctrl-C) ends it,
  and so do SIGTERM and SIGHUP to the controller.
- With no `-p` and nothing piped, each child (but one of `js --bench` or
  `js --commit`) gets `-p "Carry out your assigned task for this fresh session."` (the
  `fresh-session` snippet), so an agent never sits in an idle REPL. Swallow
  it with `%%PROMPT%%` if it should not be a turn of its own.
- Piped stdin is read once and given to every child. Each child is a fresh
  process; it opens a new chat unless the command names one (`--loop` keeps
  `--session`; LOOP repeats drop it). `JS_LOOP_CHILD` tells a child a
  controller is watching, and it hands 75/76 back instead of looping on its
  own. A repeat runs in the jail of the run that asked for it, also when that
  one had it from the chat it resumed.
- The controller prints `=== js loop attempt N, completed C/LIMIT ===` on
  stdout, even when children use `--json`.

`js --bench --loop` repeats the whole suite: one suite is one count.

## 4. Inline code as a branch

A user file's inline output is the next prompt, so code decides what the
model is asked: print one instruction when the previous stage succeeded and
another when it did not, print the list of items the model must dispatch,
print nothing but `%%PASS%%` when there is nothing to do. Examples 6 and 7
compute the next instruction this way; example 3's gate costs a turn only on
failure.

## 5. Nested js processes: agents as functions

Inline code can run js itself. A nested run inherits `JS_HOME`, so it sees
the same home, agents and logins:

```sh
answer=$(js -a fanout/writer -n -q -p "$prompt" 2>>"$OUT/js.err")
result=$(js -a fanout/judge -n --json -p "$prompt" 2>/dev/null | jq -r .answer)
```

- `-n` (`--no-save`) keeps throwaway calls out of the session list; leave it
  off to keep an audit trail (each becomes a chat in `var/sessions/`).
- `-q` makes stdout the answer alone. `--json` prints one object with
  `answer`, `ok`, `exit_code`, `session`, `model`, `effort`, `usage`.
- Run many at once with `&` and `wait`, or `xargs -P`. Each process is
  independent; keep state in files.
- Unsaved runs of one agent share `JS_WORK` (`<home>/home/<agent>/`): give
  each parallel unsaved worker its own output path.
- The whole block must finish within `INLINE_CODE_TIMEOUT` (300 s); raise it
  for long batches.
- The exit code of a nested `js -p` is its result: 0 success, 1 failure, 2
  usage or setup error, 75/76 only reach a loop controller.

This is the deterministic way to fan out: no model decides how many workers
run, which get retried, or when to stop (example 5). It is also the way to
call an agent from a script outside js.

## 6. The `task` tool: model-driven fan-out

An agent whose `tools:` include `task:eager` can start other agents. The
model writes the prompts; js runs the workers. Full contract in
subagents.md; the parts that shape control flow:

- One `task` call has one `agent_id` and a list of `tasks`, which run in
  parallel (up to `SUBAGENT_WORKERS_MAX`, 8, process-wide). Several `task`
  calls in one assistant message also run in parallel. One task returns its
  answer verbatim; several return `TASK_RESULTS agent=ID` with numbered
  answers, in order.
- **Foreground vs background depends on who calls.** A top-level agent that
  has results delivered to it (the REPL's main agent, and `-p` with
  `SUBAGENT_WAKE` on, the default) always gets handles back at once
  (`HANDLE t1 RUNNING`); results arrive later in a `<js-reminder>`, and
  `wait` is refused there. Everywhere else (inside a worker, or `-p` with
  `SUBAGENT_WAKE` off) a call waits for its workers unless it passes
  `background=true`.
- In a scripted `-p` agent whose next user file must see the workers'
  output, run with `JS_SUBAGENT_WAKE=off` (or `"SUBAGENT_WAKE": false` in the
  project's `.js/settings.json`): then a plain `task` call waits, and the next file
  expands after the workers are done.

## 7. Background handles

`background=true` (or any call by a delivered-to top-level agent) returns a
job handle `tN` with workers `tN.1`, `tN.2`, ... Actions take `handle`
(default: the newest running job, else the newest finished one):

| Action | Semantics |
|---|---|
| `poll` | per worker: state (`waiting`, `running`, `done`, `error`, `stopped`), elapsed time, tool-call count and the latest names, the last text it wrote, its session file; the whole result once done (reading it stops the reminder; a progress poll does not) |
| `wait` | block on the whole job (even given a worker handle) up to `timeout` seconds, then report; refused where results are delivered automatically |
| `send` | queue `message` for a worker: a running one gets it as a user message after its next tool result; one that already answered runs it as a further turn, and a finished one runs again in its chat |
| `kill` | `tN` cancels the job; `tN.K` cancels one worker, siblings continue, its slot reads `STOPPED tN.K was stopped before it finished` |
| `list` | your jobs and their workers' states |

The start reply names a result file under the chat's `tool-results/`
(`task-tN-<hex>.txt`). Only the agent that started a job can act on it.
Handle numbers count up per process.

## 8. Nesting and namespaces

`foo/bar` names `foo/bar/` under an agents root, any depth (`a/b/c`). A
directory can be an agent and a namespace at once (`fanout/` with its own
files, and `fanout/writer/`). Namespaced agents call each other through
`task` with the full id. Workers can start workers down to
`SUBAGENT_DEPTH_MAX` (2): the main agent is depth 0, its workers depth 1,
theirs depth 2, and a depth-2 worker's `task` call returns
`ERROR: task recursion depth limit reached (2)`. Nested js processes (§5)
are separate top-level runs and do not count toward depth.

## 9. Swarm

For long-lived peers that talk to each other on a shared bus rather than a
parent waiting on children, see the swarm section of subagents.md
(`python -m js.swarm run SPEC.json`).

## Choosing a mechanism

| You need | Use |
|---|---|
| facts the model would otherwise look up | inline code in the system prompt (static) or a user file (fresh per run) |
| a fixed sequence of model steps | `01-user.md`, `02-user.md`, ... |
| an output format or voice | a fabricated `N-user.md` + `N-agent.md` pair |
| a check after a model step | a user file whose code prints `%%PASS%%` on success and a repair instruction on failure |
| stop when a condition holds | code that prints `%%HALT%%` as the last line, under `--loop` |
| wait for something outside | code that sleeps and prints `%%LOOP%%`, with its own counter |
| a fixed fan-out, retry policy, or batch | nested `js -a ... -p` processes in one inline block |
| fan-out where the model writes the prompts | `task` with `tasks: [...]` |
| the plan picks which agents run | code prints the dispatch lines, the model makes the `task` calls |
| watching and steering long workers | `background=true`, `wait`/`poll`, `send`, `kill` |
| a different model or effort per role | separate agents with their own `agent.yaml`, called by id |
| a repeated batch with a stats table | `js --bench` (bench.md) |
| peers on a message bus | swarm |

## Patterns

These are the techniques of a well-built pipeline agent, illustrated with
one that turns a video URL into a transcript, a text score and a set of
stills (a system prompt, `01-user.md`, `02-user.md`, `agent.yaml`), plus the
ones the worked examples add. Each is confirmed in the code cited.

**P1. js prepares, the model decides.** The system prompt says it outright:
the deterministic work (download, transcription, beat analysis, frame
extraction) runs before each step reaches the model, and the model's job is
judgment. Downloading, transcribing, tiling contact sheets, building the
score: all inline. Correcting names against what the video shows and
choosing frames: the model.

**P2. A report protocol.** Every block prints tagged lines (`OUT_DIR`,
`TITLE`, `TRANSCRIPT`, `SHEET <path>`, `FIX ... replaced`, `JEV <file>: ok`,
`COUNT shots: 12, ok`, `SPACING`, `FAILED:`, `HALTED:`, `CLEANED`), and the
system prompt's "Read the reports" section says what each means and what to
do on `NOT OK`, `FAILED` and `HALTED`.

**P3. One user file per stage of judgment.** `01-user.md` (download,
transcribe, contact sheets, then "correct the transcript, choose the
shots") is one live turn; `02-user.md` (apply fixes, build outputs, check
them, then "check the results, repair, report") is the next. Because
`02-user.md` expands only after turn 1 ends (`agent_messages.initialize`
expands each entry when reached), its code consumes what the model wrote in
turn 1. Numbered headings (`## 1. Download`, `## 4. Apply the fixes`) line
the report up with the code that produced it.

**P4. The model writes a narrow artifact; code applies it.** The model never
edits the outputs. It writes `fixes.txt` (`wrong words => right words`) and
`shots.txt` (`SECONDS label`); the next block parses them strictly (a bad
line raises a clear `ValueError` that becomes `FAILED: ...`) and rebuilds
every output. Small formats are easy for a model to get right and easy for
code to validate.

**P5. A halt file as a circuit breaker.** A failing step writes
`~/.cache/<agent>/<session>.halt` and prints `FAILED: ...`; every later
block starts with `if not HALT.exists():` or `[ -e "$S/$K.halt" ] && exit 0`
and stands down. One failure stops the chain without each block knowing
what the others do, and a final "Pipeline status" block reports `HALTED:
<reason>`.

**P6. State keyed by the chat.** Blocks are separate processes, so the
output directory found in step 1 is written to
`~/.cache/<agent>/<session>.dir` and read by every later block, keyed by
`%%CURRENT_SESSION%%` with `nosession` as the fallback for unsaved runs. In
new work prefer `%%JS_WORK%%`, which js already makes unique per chat.

**P7. Idempotent steps.** The download is skipped when the video exists,
transcription when the raw JSON exists, and the fix step always starts from
a saved raw copy ("Always starts from the raw transcript, so a rerun is
safe"). Reruns, by the model or by a LOOP, cannot compound errors.

**P8. Machine-checked cuts.** Output files pass gates before the model is
told they are done: `jev choice ... --check-order` on `lyrics.txt` and
`song-for-ai.txt` (a stable "yes" only), a shot count of 10 to 12, a 2 s
spacing check. A failing jev gate prints `NOT OK` and writes the halt file;
the count and spacing gates print `NOT OK` and exit before the cleanup, so
the scratch files stay for the repair.

**P9. Fail into the prompt.** Every block catches its own errors, prints
`FAILED: <step>: <last lines>` and exits 0, so the model is told exactly
what broke (`promptexpand` would otherwise drop the output of a
silent non-zero exit).

**P10. A repair map.** The prompts tell the model how to recover: finish
the remaining steps with the shell, and where their code is
(`%%CURRENT_AGENT_DIR%%/01-user.md`, in order). The model can rerun the exact
code by hand.

**P11. Inputs by environment, `-p` as a go signal.** The URL comes from
`$URL` (`URL="https://..." js -a clip2text -p go`), so it never has to
be quoted into code, and the first block halts with the usage line when it
is missing. Inline code sees the full process environment.

**P12. Tools for the right job inside a block.** Bash for glue, Python for
logic, a Python heredoc run with `uv run --with librosa` for a dependency
the agent's interpreter lacks, `ThreadPoolExecutor` to extract frames in
parallel. Heavy logs go to a file and only a summary line is printed.

**P13. The free gate** (example 3, 6, 7, 8). A user file whose code prints
`%%PASS%%` when the previous turn's output is right and a repair instruction
when it is not. A good run pays nothing for the check.

**P14. The computed control word** (examples 3, 4). The block that inspects
the world prints `%%HALT%%` or `%%LOOP%%` as its last line.

**P15. Inline dispatch** (example 6). Code chooses the agents; the model
makes the calls and assembles the replies.

**P16. js-side fan-out with selective retry** (example 5). Parallel nested
`js` runs, a deterministic check plus a model judge, retry only failures
with the reason, bounded rounds, a summary for the lead.

**P17. Stage checks between task stages** (example 7). Map with `task`,
validate the files in the next user file, print the reduce instruction, PASS
the final check.

**P18. The supervisor** (example 8). Background job, `send` to steer, `wait`
with a timeout, `poll`, `kill` the straggler, replace it in the foreground.

## Mistakes, and what to do instead

| Mistake | Instead |
|---|---|
| `%%VAR%%` inside backticks in prose | keep variables outside one-line code spans |
| `!{python3 x.py}` | `!{sh python3 x.py}` or `!{python ...}` |
| `{{HOME}}` inside a code body | `$HOME` / `os.environ`; only `%%VAR%%` is substituted in bodies |
| a block that fails silently (non-zero, no stdout) | catch, print `FAILED: ...`, `exit 0` |
| `%%PROMPT%%` pasted into shell code | use it in prose or as a simple word; pass arbitrary input by environment variable or file |
| text after the block that prints a control word | the control word must be the last line; prose goes above |
| a hand-started `%%LOOP%%` with no bound | a counter file that HALTs, or `--loop N` |
| `-p` text the run does not need as a turn | name `%%PROMPT%%` in a user file |
| a scripted `-p` orchestrator whose next file expects finished workers, with wake on | `JS_SUBAGENT_WAKE=off` |
| `task` model/reasoning set on a hunch | let each agent's `agent.yaml` choose; set them only when the operator names them |
| a worker told to run a long command without waiting | the shell tool returns a handle after `SHELL_WAIT` (120 s); say "wait until it has finished" if it must |
| expecting a subagent's user files to see the task text | `%%PROMPT%%` is empty in a worker; put what it needs in the task text |
| relying on `%%LOOP%%`/`%%HALT%%` inside a worker or the REPL to stop anything but the exchanges | they only end the exchanges there |
| long inline orchestration hitting 300 s | `JS_INLINE_CODE_TIMEOUT=900` |
| parallel unsaved nested runs writing to `$JS_WORK` | they share it; give each its own path |
