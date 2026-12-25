# JS Mark: the js benchmark

The scores so far are in [bench/jsmark/scores.md](../bench/jsmark/scores.md).
When to run it comes first here. The spec after it is the owner's definition,
copied in whole: its names, structure and formulas are fixed, and a problem
with one is reported rather than changed. The implementation is `bench/jsmark` (`just jsmark`); how it is
built, what it writes and what it could not build as written come after the
spec.

## When to run it

After every change made for speed, once it is committed:

    just jsmark

That is every mark five times, against the
stored baseline, on whichever of the owner's machines is freer: an hour for
f8ccb92b on a Ryzen 9600X, two and a quarter for the slower 0d9fbf24. At
the end it adds the commit's line to `bench/jsmark/scores.md`; commit that line
with the change's branch:

    | 2026-12-24 | 9d9fe389 | ryzen-9600x | 222 ±23 | 173 ±7 | 685 ±4 | 333 ±6 | 198 ±3 | **260 ±10** | 6% | scripts/claude2js copies a Claude Code chat into js |

100 is the js of 0d9fbf24 on that same CPU, so compare lines of one CPU. A
run during which other programs took over 10% of the machine is taken again; a
line that still says `noisy` is worth little: run it again when the machine is
free, and the new line replaces it.
While working on one thing, run its test alone (`just jsmark --test tool.read`,
seconds); only a run of every mark adds a line.

### The machines

`just jsmark` asks each machine it knows how busy it is and runs on the one
with no JS Mark running and the lowest load for each of its threads. It says which
and why:

    jsmark: running on tower: load for each thread 0.09, here 0.32 and a JS Mark running

`--on NAME` picks one; `--on here` is the machine it is started on. A machine
that does not answer in 5 seconds is skipped. The other machines are the
owner's setting, outside git, in `~/.config/jsmark/machines.toml`: a line for
each, its name and the command that runs a command line there. With no file it
runs here.

    tower = "ssh tower"
    attic = "ssh tower ssh attic"

A run on another machine sends the js under test (a commit, or the checkout
with its uncommitted changes) and this checkout's benchmark there, and brings
the whole results directory back; the comparison, the baseline and the scores
table are written here. It needs `tar`, a C compiler and Rust there, and works
only in `~/.cache/jsmark-box`. `--profile lowend` and `--backend evalterm` run
here unless `--on` says otherwise.

### A CPU with no baseline

    just jsmark --on NAME --record-reference

measures 0d9fbf24 there, every mark, and writes
`bench/jsmark/baselines/<cpu>.json`. With `--mark` it records one mark again,
which is what a changed or new case needs.

## The spec

This replaces snap-spec.md. It is the definition the eval rig implements.
Names, structure and formulas are fixed; report a problem with one rather
than changing it.

### The idea

A mark is one part of js, blasted with every single thing that part can do.
Not a chosen sample: every function, every command, every option, every
mode, every refusal, each fired with real data, and timed. Change anything in
that part and its mark moves.

The cases are enumerated from js itself (the keymap, the command tables, the
tool registry and each tool's schema, the task tool's actions, the argument
parser, the inline subsystems). A test fails when something that part can do
has no case, so a new key, command, tool, parameter or flag is covered the
day it is added.

### The marks

#### REPL Mark
The real REPL in the eval terminal, blasted with everything that happens in
REPL mode:
- every key binding in the keymap, and typing;
- every slash command, with every op and every kind of argument it takes
  (`/window` and each of its ops, `/set` and `/fset` showing, setting,
  clearing and listing, `/agents`, `/help` on everything, and the rest);
- everything the screen draws: an answer in every markdown element,
  reasoning, each tool's exchange at each display level and in each state,
  every kind of notice, the status bar's states, pickers;
- folding, paging, scrolling, resizing, switching and splitting windows.
The whole blast runs three times: with js idle, with js hammered (16
scripted subagents streaming and running tools), and deep in a chat 100
times the standard length. Time for a case: key in to frame out, taken as
(p50 + p95) / 2.

#### Tool Mark
The tools themselves, called directly with no model, blasted with every way
each can be used:
- every tool in the registry;
- for each, every parameter, every mode and every combination that changes
  what the tool does. For `read`: a whole text file small and large, a line
  range, a byte range, both together, very long lines, no line breaks, a
  PDF, an image, a notebook, with and without line numbers, the same lines
  read again, a file too large to read whole, a path that does not exist;
- every refusal and error path;
- real data through each: files from 1 KB to tens of megabytes, results
  that hit the caps and spill, parallel batches of read-only calls.
Time for a case: call to result. The whole mark runs in a few seconds.

#### Agent Mark
Subagents, with a scripted model, blasted with every action and shape:
- one worker, 8, 32; nested to the depth limit; foreground and background;
- every task action: run, list, poll, wait, send, pause, resume, kill, on a
  worker, on a task and on a subtree;
- a worker that fails; a worker that is refused; an agent outside `subagents/`,
  which a task call refuses.
A task call must name an agent under `subagents/`, and most stock agents name
their own model, so the workers are two agents the bench writes into its
home (`marks/agent.py` `install_workers`): `subagents/jsmark-worker`, on the
run's model with a shell, and `subagents/jsmark-nester`, with the task tool.
REPL Mark's workers run as `jsmark-worker` too.
Time for a case: action to its completion or acknowledgement, with the model
time taken out.

#### CLI Mark
The command line, blasted with every way js is started and every command:
- `-p`, pipes, `--json`, `--json-stream`, with a scripted model: start to
  answer, with the model time taken out;
- every flag and every `js` command, each against a prepared home (the
  listings, `js expand`, `js init`, `js rotate`, `js demo`, and the
  rest);
- starting the REPL to its first prompt; resuming a standard chat and a deep
  one.

#### Prompt Mark
Prompt assembly, blasted with every form:
- every inline directive and subsystem, inline and fenced, every built-in
  variable, every escape, a failing directive, a missing file;
- loading an agent across layers, a nested agent, model profiles, message
  files and control words, benchmark files.

### Tests: what each mark is made of

A mark on its own is too coarse to work on, so every mark is made of named
tests, the way a CPU mark is made of integer math, compression and the rest.
Every test has its own score, printed in the scorecard and targetable alone.
The levels are: JS Mark, marks, tests, cases.

A test's score is the geometric mean of its cases. A mark is the geometric
mean of its tests (not of all its cases, so a test with many cases does not
outweigh one with few).

#### REPL Mark tests
Each runs idle, hammered and deep; the test's score is the geometric mean of
the three, and the scorecard shows the three beside it.

| Test | Cases |
|---|---|
| Typing | characters appearing at typing speed |
| Typing burst | a fast burst of characters; a held key |
| Cursor | every cursor movement key: character, word, line, start, end |
| Deleting | backspace, delete, kill word, kill line, yank |
| Multi-line input | a prompt of many lines: newline, moving between lines, growing the input box |
| Ex line | the vi `:` line and every editing-mode key |
| Paste | bracketed paste of a line, a page and a very large block |
| Image paste | an image pasted from the clipboard into the prompt |
| Attach | `@path` and `-f` style attachments typed in a prompt |
| Completion: commands | Tab on slash commands and their ops |
| Completion: settings | Tab on setting and fset names and on their values |
| Completion: names | Tab on paths, agents, models, sessions, skills |
| History recall | previous and next prompt, through a long history |
| History search | searching the prompt history |
| Submit | Enter to the prompt being accepted and the turn starting |
| Steering | a line typed while a turn runs, queued and delivered |
| Interrupt | Esc and Ctrl-C on a running turn, a running tool, a streaming answer |
| Help | /help on its own and on every command, setting and fset entry |
| Settings | /set, /save: showing one, setting, clearing, wildcard listing |
| Fset and themes | /fset on every kind of entry, switching THEME and CODE_STYLE |
| Session commands | /session, /name, /new, /stats, /copy, /view |
| Compaction | /compact in each form, and automatic compaction arriving |
| Model commands | /model, /model list, /model refresh |
| Agent commands | /agent, /agent prompt, /tools, /skill |
| Job commands | /jobs, /cancel |
| Shell commands | /cd, /jail add, /jail drop, /exec, /alias, /on |
| Demo | /demo opened on each group, redrawn by a setting change, closed |
| Window open and close | new, kill, kill_others, kill_finished, reopen |
| Window switching | next, previous, back, goto, by number and by name |
| Window splits | show, hide, hide_others, swap, grow, shrink, size, balance |
| Window list | list, name, number, move, the overview with 32 windows |
| Many windows | switching and listing with 100 windows open |
| Fold reasoning | fold and unfold of reasoning blocks |
| Fold results | fold and unfold of tool exchanges and long results |
| Paging | page up and page down through the scrollback |
| Scrolling | line scroll, jump to top, jump to bottom |
| Resize | the terminal made smaller, larger, very narrow, very short |
| Answer text | a streamed answer of plain paragraphs, at 20 and 100 chunks per second |
| Answer structure | headings, lists, quotes, links, rules arriving in chunks |
| Answer tables | narrow and wide tables arriving in chunks |
| Answer code | fenced code with and without a language arriving in chunks |
| Reasoning | streamed reasoning in both looks, calm and `DEBUG` |
| File tool rows | read, write, edit, search exchanges in both looks |
| Shell rows | a shell command with live output, a handle, a long result |
| Kernel rows | a kernel cell with code, output, an error, in both looks |
| Tool row states | ok, an answer of no, failed, cancelled, refused, timed out |
| Diffs | file diffs small and large |
| Images | an image result and an attached image drawn |
| Notices | every kind of notice and message line arriving |
| Subagent notices | start and end lines for 1, 8 and 32 subagents |
| Status bar | every status bar state and the spinner |
| Pickers | the session, model and skill pickers opened, moved through, closed |
| Agents view | the agents pane opened, updating with 32 agents, acted on, closed |
| Startup view | the banner, and a resumed chat being redrawn |

#### Tool Mark tests
One test per tool in the registry, named for the tool (Read, Write, Edit,
Search, Remove, Shell, Kernel, Toolbox, Fetch, Browse, Skill, Tool
discovery, and every other one the registry holds), each
covering every way that tool can be used as described above. Plus:

| Test | Cases |
|---|---|
| Batches | read-only calls in parallel at every width up to PARALLEL_TOOLS_MAX; mixed batches |
| Results | results at every size across the caps: inline, previewed, spilled to a file |
| Refusals | every tool's refusal and error paths |

#### Agent Mark tests

| Test | Cases |
|---|---|
| Start | 1, 8 and 32 workers started; time to each one's first request |
| Nesting | workers starting workers to the depth limit, and one past it |
| Background | background tasks, their results delivered |
| Watching | list and poll on a worker, a task, a subtree, with 32 running |
| Steering | send to a running worker, to a task, to a finished worker |
| Pausing | pause and resume of a worker and a subtree |
| Stopping | kill of a worker, a task, a subtree |

#### CLI Mark tests

| Test | Cases |
|---|---|
| Print | `-p` in every form: text, stdin, files attached, with each run option |
| JSON | `--json` and `--json-stream` runs |
| Listings | every `--list-*` in text and JSON, with every filter |
| Commands | every `js` command with every option |
| Start | the REPL to its first prompt, on an empty and on a full home |
| Resume | resuming a standard chat and a deep chat, by name, by key and by `--last` |
| Sessions | saving, listing, searching, renaming, compacting a chat |

#### Prompt Mark tests

| Test | Cases |
|---|---|
| Variables | every built-in variable and environment form, every escape |
| Includes | file includes: present, missing, large |
| Shell | sh and bash inlines, inline and fenced, succeeding and failing |
| Code | python, node and c inlines |
| Agents | loading an agent across layers, nested, with model profiles |
| Messages | message files, fabricated turns, control words, benchmark files |

### Scoring

Each case has a reference time: what that case took at the reference commit
on the reference machine, recorded once in a file in the repo.

    case score = 100 * reference time / measured time

A test is the geometric mean of its cases' scores and a mark is the geometric
mean of its tests' scores, so no single fast case can hide a slow one. 100
means "as fast as the reference". 400 means four times as fast.

A case that produces the wrong result (the tool's output, the screen's
content, the command's exit and output are checked against what is expected)
scores 0, is named, and voids its mark: the mark prints VOID and why.

JS Mark is the weighted geometric mean of the marks:

| Mark | Weight |
|---|---|
| REPL Mark | 0.35 |
| Tool Mark | 0.25 |
| Agent Mark | 0.15 |
| CLI Mark | 0.15 |
| Prompt Mark | 0.10 |

A void mark voids JS Mark.

### Machine profiles

The condition dials (cores, CPU quota, disk throughput, GPU or software
rendering, terminal size) are not marks. A named profile sets them for a
whole run and every mark is taken under it; the scorecard states the
profile. Two profiles ship: `full` (the machine as it is) and `lowend` (one
core at 50% quota, disk at 5 MB/s, software rendering). Reference times are
recorded under `full`.

### Running and reporting

- One mark alone (`--mark tool`) or one test alone (`--test tool.read`,
  `--test repl.folding`), with a target (`--test tool.read --target 400`
  exits 0 only when met), a profile (`--profile lowend`), a saved baseline
  and a comparison against it that shows each mark's change.
- Tool Mark and Prompt Mark finish in seconds; any single mark in about two
  minutes.
- A mark prints as `Tool Mark 143 ±2`: the mean of 5 runs and their
  standard deviation; a change within twice the spread is labelled noise.
- Under each mark: every test with its score and spread (REPL tests with
  their idle, hammered and deep scores), and under each test its lowest-
  scoring cases with their time and reference time, since those are what to
  work on.
- The scorecard states the commit, the machine, the profile and the
  reference it was scored against.

## The implementation

### Running it

    just jsmark                                   # every mark, on the freer machine
    just jsmark --on here                         # on this machine
    just jsmark --mark tool                       # one mark
    just jsmark --test tool.read --target 400     # one test; exit 0 only when it scores 400 or more
    just jsmark --test repl.folding               # both folding tests (a spec name for a group)
    just jsmark --profile lowend                  # one core at 50%, disk at 5 MB/s, software rendering
    just jsmark --commit B --against A            # measure A, then B, and compare them
    just jsmark --save-baseline before            # keep this run's scorecard as a baseline
    just jsmark --baseline before                 # compare this run against it
    just jsmark --record-reference                # time 0d9fbf24, which is 100, on this CPU
    just jsmark --list                            # each mark's tests and case counts
    just jsmark --gaps                            # what js can do that no case fires
    just jsmark --probe                           # which profile dials work on this box
    just jsmark --backend evalterm                # use the eval terminal for REPL Mark
    just jsmark --condition idle                  # REPL Mark under one condition only

### Where the code is

`bench/jsmark/run.py` is the runner. The package `bench/jsmark/jsmark/` holds:

| module | what |
|---|---|
| `score.py` | the arithmetic: case time, case score, geometric means, void, spread, noise |
| `results.py` | the results directory, the baselines, the scores table, the scorecard as data |
| `machines.py` | the machines, which is freer, and a run on another one or of another commit |
| `load.py` | how much of the machine other programs used during a run |
| `report.py` | the scorecard and the comparison as text |
| `cases.py` | a case and how the child samples it |
| `counters.py`, `../counts.py` | the instruction counter, and what its files say |
| `child.py` | one run of Tool, Prompt or Agent Mark inside the js under test |
| `marks/*.py` | each mark: its cases, its listing (what js can do) and its `gaps()` |
| `complete.py` | Tool Mark's completeness rules |
| `model.py` | the scripted model: an OpenAI-compatible server driven by `jsmark:` directives |
| `launch.py` | js's own entry point with the search APIs and models.dev pointed at stand-ins |
| `standins.py` | the stand-in web service and Jev client |
| `terminal.py` | the pty and eval-terminal backends REPL Mark drives |
| `homes.py`, `data.py`, `chat.py` | the homes, files and chats the cases run against |
| `profiles.py` | the machine profiles, as systemd scopes |

### The js under test

With nothing named it is this checkout as it is; `--js-root DIR` names another
one. `--commit REV` (and `--against REV`, on the same machine) is sent with
`git archive`, no worktree registered, to `~/.cache/jsmark-box/runs/<run>` of the
machine it runs on, this one included. There it gets the environment of its
own `uv.lock` on the Python the CPU's baseline was recorded with, Chromium, js's
command-line tools as this machine has them, and its Rust parts; after the run
its tree is deleted, and the downloads and Rust builds stay for the next.
A run whose connection ends stops itself.

The runner puts the js under test first on `sys.path` before importing js, so
the enumeration of keys, commands, parsers and settings reads that js. One
benchmark measures every commit: where js's own functions changed since
0d9fbf24, `jsapi.py` calls each as that js has it.

Every js process gets a home the benchmark builds, a private `HOME` and a git
identity, and none of the caller's `JS_*` variables. js runs in a work directory
outside any repository (`~/.cache/jsmark/work/<run>`, or `JSMARK_WORK`), linked
from the run's results directory, so it never takes the bench checkout as its
project and reads no `AGENTS.md` or `.js/` from it. The run's `HOME` is that
work directory, with its dotfiles (`XDG_*`) below it, so js's search for a
project `.js/`, which stops at `$HOME`, never reaches the operator's home and
takes the operator's `~/.js` for a project layer. Nothing reads or writes the
operator's own js home.

### Time

A case's time in a run is (p50 + p95) / 2 of its samples. The spec gives that
rule for REPL Mark; it is used for every mark. Model time is taken out with the
scripted model's request log: each request is one line with its arrival and
the end of its stream (CLOCK_MONOTONIC), and the union of the requests
overlapping a case is subtracted. Each CLI Mark case slot has a model of its
own, so its log holds only that case's requests. REPL Mark subtracts only the
conversation's own requests (`agent: main`); the hammered condition's workers
and a case's subagents are js's work going on meanwhile.

REPL Mark times key in to frame out, except that streamed chunks are timed
from the scripted model sending them to their appearance on screen. For
keys on the pty backend the interval is from the key
written to the bytes after which the screen (pyte) shows the effect. On the
eval terminal it is the key's `key_in` record to the `commit` of the frame
whose dump first showed the effect, both from foot's timeline.

A sample that is not a positive time is a wrong result, because a check that
held before its key or a wait shorter than its model time cannot time
anything. So is a case that produced no samples.

### Checks

A case whose result is wrong scores 0, is named, and voids its mark. Tool
Mark checks each tool's output. CLI Mark checks the exit code and the output.
Prompt Mark checks the expanded text, and Agent Mark checks each action's
result. A REPL case checks the screen: what a command draws above the input
(Enter clearing the line is not an effect), the input line for editing keys,
and the cursor for movement. Answer checks use a token unique to each sample
(`tag=uNNNN`, which the scripted model puts in its answer), so a later sample
never finds an earlier one's text. `Session.line` precedes a checked command
with an untimed marker line, so an output that fills the screen the way the previous
sample's did still reads as new. Such a line must start at the
prompt: one typed into a picker left open is wrong. After a wrong case the
prompt is brought back, or the session is restarted, so one case cannot spoil
the next.

A turn is over when the prompt is drawn and the status bar's spinner has
stopped. The spinner tracks the window on screen, not hidden hammer workers.
Under the hammered condition `idle_prompt` waits only briefly for the spinner.
Except for startup and cases that restart the hammer, a hammered case that
leaves js running also needs a hammer worker's request to finish after the
case started, or it is wrong.

A case runs from a state its key or command changes: enough windows for
`Ctrl-W N`, a hidden window with a worker still streaming for `Ctrl-W +`, two
windows with rows of output for the split ops, and scrollback for paging. A
`/window` op that draws nothing (`name`) is timed to the prompt back and then
checked in `/window list`. Every window case ends with the main conversation
alone on screen, and `/window agent` runs in a window of its own, since it sets
the current window's agent.

### Counting instructions

    just jsmark --counts before.jsonl                       # every mark
    just jsmark --mark tool --counts after.jsonl            # one mark, test or case
    uv run python bench/jsmark/counts.py before.jsonl after.jsonl

A time depends on what else the machine does; the instructions a case takes
hardly do. `--counts FILE` writes one JSON line for every sample, `{"id", "ms",
"ins", "cyc"}`: the user-mode instructions and cycles of js, its threads and
the programs it starts, without the bench, the scripted model and the terminal
reader (`counters.py`, `perf_event_open`). The file's first line names the
commit. It is one run, two samples a case (the deep chat's resume, minutes at
0d9fbf24, has one), and it prints each wrong result instead of a score.

Tool, Prompt and Agent Mark count in the js under test around each sample, so
the case's own check is in the number. CLI Mark counts each process from its
first instruction. REPL Mark counts from the key a case times to the next key
after it, or to js at rest: what js does after the frame is in the number.
Hammered, the workers' work is in it too. REPL Mark counts two cases more, in
no score: `repl.counting/start-to-prompt`, and `repl.counting/idle-10s`, js left
alone for ten seconds in each condition.

`counts.py` takes each case's cheaper sample and prints, for one file, what the
tests and marks cost, and for two the second over the first, with the cases that
got dearer.

### Scoring and the baselines

`bench/jsmark/baselines/<cpu>.json` holds each case's reference time on that
CPU (a REPL case's key is `id@condition`): the spec's reference, and one for each
CPU because times of two do not compare. It has the commit, hardware, Python,
profile, number of runs and load it was recorded with too. The file is named for the CPU
as its model name says it (`ryzen-9950x`), and a run finds the one of the CPU
it is on. Without one its cases are timed, not scored, and the scorecard says how to
record one. The commit is always 0d9fbf24 (`results.BASELINE_COMMIT`).
The Ryzen 9600X's is recorded, and an old js is measured with the benchmark of
its time: 1f57c4cf's for 0d9fbf24 and 0c20a24b, whose file tools took other arguments.
`--record-reference` refuses to run off profile `full`, with fewer than 5 runs,
without all three REPL conditions, or when `bench/jsmark` has uncommitted
changes; a void mark is not recorded. REPL Mark is scored only on the backend
its times were taken on (the eval terminal waits for a frame, the pty for
bytes).

A case the baseline does not have is something 0d9fbf24 could not do, such as
the help of a setting added since. It is timed and checked, a wrong result
voids its mark, and it is in no score: 100 is that js, so only what both can do
compares. The scorecard counts these cases. A case js has since lost is in no
score either.

`results.rescored` scores a scorecard again from each case's time in each run,
so a run keeps its worth when a baseline is recorded after it.

### The load

A run's load is the share of the machine's CPU time that went to other
programs while it ran: all of it (`/proc/stat`) less what the benchmark and
everything it started used (`load.Meter`). The load average cannot say it,
since the benchmark is most of it. The scorecard, `scorecard.json`, a baseline and a
scores line carry the highest share of any run, and over 10% (`load.NOISY`)
they say noisy. A noisy run is taken again, up to as many times as the mark
has runs, and the quietest are kept. Which machine to run on is decided by the load average before
the run, when the benchmark is not in it.

### Conditions (REPL Mark)

The conditions run side by side, each a js, a scripted model and a reader in a
process of its own, and the idle cases in two such sessions, since they take
as long as two of the others. Under a profile that limits the cores, and on the
eval terminal, they run one after another. A case is sampled three times a
run, a slow one twice, each entry of a long list (`/help` on every setting) once.

- idle: js at its prompt.
- hammered: 16 scripted workers started with the task tool before the first
  case, each streaming 20 chunks a second and running a shell call every
  round, for longer than the session lasts. The session ends them when js
  exits.
- deep: js resumed on the deep chat, the standard chat 100 times over
  (`chat.py`). An untimed first turn lets js compact it before the cases.

### Completeness

Each mark's listing is what the js under test can do, read from js itself:
the registry and each tool's schema, the keymap (`keys.ACTIONS`), the REPL
command table, `/window` ops, the settings registry and `/fset` entries, each
command's completion kind, the main parser and each `js` command's parser,
the task tool's actions, and the inline subsystems, variables, escapes and
control words. Next to it is what each case covers. `gaps()` lists everything
no case fires. `just jsmark --gaps` prints the gaps, and
`tests/test_jsmark_complete.py` fails on any; it also checks that a listing
missing a case reports it. `tests/test_jsmark_score.py` pins the arithmetic.

### Profiles

`full` is the machine as it is. `lowend` runs every js process in a transient
`systemd-run --user` scope: one core (`AllowedCPUs`) at a 50% quota
(`CPUQuota`), with read and write bandwidth at 5 MB/s on the block device the
work directory is on, and pixman as the eval terminal's compositor renderer.
The scripted model and the stand-ins run outside the scope, on the cores js is
not given. `--probe` says which dials take effect on this box. Under a profile
that limits cores, CLI Mark runs its cases one at a time.

### Results

Every run writes `bench/jsmark/results/<run-id>/` (gitignored):

    rig.jsonl                    the live log: one JSON object per line
    scorecard.json               the final scorecard, with every case
    scorecard.txt                the scorecard as printed
    runs/<mark>-<n>.jsonl        raw samples for Tool, Prompt and Agent Mark
    cells/repl-<cell>-<n>/       REPL Mark: timeline.jsonl, screens/*.txt, model.jsonl,
                                 and foot-timeline.jsonl on the eval terminal
    model.jsonl                  the model log of Agent Mark (CLI logs per slot)
    work -> ~/.cache/jsmark/work/<run-id>   (target deleted after the run unless --keep-work)

Each `rig.jsonl` record has `t_ns` (CLOCK_MONOTONIC, the eval terminal's clock)
and `ev`: `run` (commit, machine, profile, baseline, marks), `cell_start` and
`cell_end` (a mark, or a REPL condition), `load` (a mark's run and the share others took), `result` (`cell`, `action` = case id,
`run`, `n` samples, `time_ms`, `wrong`), `score` (`overall`, and per mark
`group`, `label`, `mark`, `void`, `actions`) and `run_end`. A REPL timeline
record is `{"t_ns", "ev": "start"|"key"|"pty_write"|"pty_read"|"resize"|"dump"|"mark"|"zero_sample", ...}`.
`scorecard.json` is the scorecard as data (`results.scorecard`), with `cases`:
each test's cases pooled over the runs, and their time in each run. Neither
file names the machine, its user or a path in their home.

### What could not be built as written

- REPL Mark's Demo test opens and closes `/demo` and `/demo colors`, not
  each group separately or a redraw after a setting change.
- Tab completion of session and skill names, and of `/window`
  ops: no command declares that completion (`Command.complete`), so there is
  nothing to time.
- `/help` on every command: `/help VERB` prints the whole command list (help
  handles `set NAME`, `fset NAME` and `window` separately), so the cases for
  ordinary verbs check that the list shows the verb.
- Paste on the eval terminal: the protocol has no paste request, so a
  bracketed paste goes on the compositor's clipboard (`wl-copy`) and foot
  pastes it with its own binding (Control+Shift+v).
- Moving through the model picker: it lists the models of logged-in
  providers. The bench home has none, and a login made for the case becomes
  the session's provider, so the picker is opened and closed but not moved
  through.
- browse's fixed settle window (`_BROWSE_SETTLE_SECONDS`, 5 s, a constant) is
  set to 0 in the child, because timed as written every browse case would
  measure that sleep.
- Agent Mark raises SUBAGENT_WORKERS_MAX to 96 and SUBAGENT_TREE_MAX to 64 so
  32 workers fit in one call with the watched ones beside them; the depth cap
  is js's own.
- "Any single mark in about two minutes" does not hold for REPL Mark: a run of
  f8ccb92b's 2021 cases takes 8 to 9 minutes, CLI Mark and Tool Mark 1 to 2, the
  others less.
