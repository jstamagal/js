# Handoff: JS Mark, the js benchmark (unfinished)

Delete this file before the branch is merged. It exists because the session
building JS Mark had to end mid-job.

## The job

Build JS Mark exactly as `~/.js/work/js-agent-docs/jsmark-spec.md` defines it
(read it whole first; it is fixed). Five marks (REPL 0.35, Tool 0.25, Agent
0.15, CLI 0.15, Prompt 0.10), each made of named tests made of cases; case
score = 100 * reference / measured, test = geomean of cases, mark = geomean of
tests, JS Mark = weighted geomean; wrong result = 0 and VOIDs the mark;
5 runs, `Mark 143 ±2`; profiles `full` and `lowend`; `--mark`, `--test`,
`--target`, `--profile`, baselines and comparisons. Completeness tests must
fail when js can do something a mark has no case for.

Other requirements from the brief:
- REPL Mark through the eval terminal (`~/Repos/foot`, branch eval-terminal,
  protocol in `~/Repos/foot/EVAL-TERMINAL.md`), with a plain pty behind the
  same interface until it works.
- Results as machine-readable files the eval dashboard can read.
- The spec copied into the repo as docs.
- Tests for the benchmark's own logic, `just lint`.
- Record the reference times from origin/integration on yoda under `full`.
- Commit as John Stamagal <jstamagal@gmail.com>, and leave merging to the owner.
- Never touch `~/js` (held on an older commit) or the real `~/.js`.

**The owner's correction:** bench/harness is being removed. Take nothing
from it, call nothing in it, don't mention it. Only `bench/swarm/fake_llm.py`
stays, and JS Mark doesn't use it (it has its own `jsmark/model.py`).

## Where everything is

- Worktree `~/.js/worktrees/js-jsmark`, branch `jsmark` (from origin/integration
  c7af0c28). Pushed to GitHub (origin/jsmark). No PR yet: the GitHub API rate
  limit refused `gh pr create`. Open a draft PR against `integration`.
- Code: `bench/jsmark/` (runner `run.py`, package `jsmark/`, marks in
  `jsmark/marks/{tool,prompt,cli,agent,repl}.py`). Entry: `just jsmark ...`.
- Results: `bench/jsmark/results/<run>/` (gitignored). Currently empty: the
  debug runs were deleted. `--keep-work` keeps a run's work directory, which
  can reach many GB for CLI Mark (a home copy per case), so use it only to
  debug.
- `/tmp/jm/` holds throwaway probe scripts from this session. They're disposable.
- The worktree's `tools/bin` was filled by running
  `JS_HOME=/tmp/jm/installhome .venv/bin/python -m js.tool_binaries`. `just sync`
  fails on that step because it reads the real `~/.js/jsrc`, whose `THEME dark`
  this build rejects.

## How it works (decisions a reviewer needs)

- The runner (`run.py`) picks the js under test: this checkout, `--js-root DIR`,
  or `--commit REV`, which is exported with `git archive` into
  `results/trees/<sha>` with `tools/bin` symlinked, so no worktree gets
  registered. It puts that root first on `sys.path` before importing js
  (`import_js_under_test`), so CLI and REPL enumeration read the js under test.
- Tool, Prompt and Agent Marks run in-process in a child (`jsmark/child.py`)
  started with PYTHONPATH=<js root>:bench/jsmark and JS_HOME set to a home the
  bench builds. CLI and REPL Marks start js through `jsmark/launch.py`, which
  is js's own entry point with the search APIs and models.dev redirected to
  local stand-ins.
- Every js process gets a home the bench builds (`homes.py`), a private HOME
  with a git identity, and no JS_* from the caller.
- Case time = (p50 + p95) / 2 of its samples. The spec gives that for REPL;
  it's used everywhere. Model time is subtracted using the scripted model's
  request log (`model.py`: `model_intervals`, `union_ns`). CLI cases run in
  8 parallel slots, each slot with its own model server, so the subtraction
  is per case. Under a profile that limits cores they run one at a time.
- A case with no reference time is shown as "without a reference" and left
  out of the geomean.
- `task` and the agent-named tools are covered by Agent Mark. Every other
  registry tool is a Tool Mark test.
- Stand-ins (`standins.py`): a local HTTP service (pages, the serper, tavily,
  exa and context7 shapes), a stdio LSP server, and a Jev client. browse's
  fixed 5 s `_BROWSE_SETTLE_SECONDS` is set to 0 in the child, because a
  constant sleep would otherwise be all it measures.
- Profiles (`profiles.py`, taken from the old eval-rig): systemd-run `--user`
  scopes. `just jsmark --probe` shows cores, quota and disk all **ok** on yoda.
  Renderer only applies to the eval terminal (gpu = gles2, software = pixman).
- Results layout matches what the dashboard adapter already expects
  (`~/.js/worktrees/js-eval-dashboard/bench/evaldash/adapter.py`): `rig.jsonl`
  (events run, cell_start, result, cell_end, score, run_end, with `t_ns` on
  CLOCK_MONOTONIC), `cells/<cell>/timeline.jsonl` and `screens/`,
  plus `scorecard.json`, `scorecard.txt` and `runs/`.
- Agent Mark raises SUBAGENT_WORKERS_MAX to 96 and SUBAGENT_TREE_MAX to 64
  (the spec wants 32 workers, and 34 are kept running for the watching
  cases). The depth and children caps stay stock.

## State of each mark (all on origin/integration code)

| Mark | Cases | One run takes | Wrong | Completeness gaps |
|---|---|---|---|---|
| Tool | 335 | ~90 s | 0 | 0 |
| Prompt | 110 | ~5 s | 0 | 0 |
| CLI | 255 | ~135 s on 8 slots | 0 | 0 |
| Agent | 46 | ~22 s | 0 | 0 |
| REPL | ~600 planned | too slow, see below | being fixed | not run yet |

Tool Mark's time is mostly real waits: Chromium in browser_probe, kernel
handles, shell handles with their 1 s minimum wait, and the 10 MB write.
CLI Mark's is mostly the three deep-chat resumes (about 55 s each in parallel:
compaction of a chat 4x the context).

The case counts come from each mark's `--list` (`just jsmark --list` once
REPL works). The completeness checks are `gaps()` in each mark module, plus
`complete.tool_gaps`.

## REPL Mark: what's left (`jsmark/marks/repl.py`)

Works on the pty, idle condition: typing, burst, cursor, deleting, paste,
image paste (via `PASTE_IMAGE_COMMAND`), attach, completion, history, submit,
interrupt, multi-line, ex line.

Next, in order:
1. tool-row-states `no`, `failed`, `refused` and `timed-out` read 0.0 ms. `_row`'s
   check (`"jsmark-done" in screen`) sees the previous case's text. Use
   `shows("jsmark-done")` (a new line) instead of a whole-screen search.
   Check the other `_row` users too.
2. Run every REPL test on idle (`--condition idle`), fix wrong cases, then
   hammered and deep. Hammered starts 16 workers (`_start`). Deep resumes
   `jsmark-deep`, which may take minutes: time that once and reuse the session.
3. Speed: a check that never comes true waits WAIT_S (10 s). Help has one
   case per setting (275), fset entry (29), command and window op, each one
   sample a run.
4. Not offered by this build, reported by `not_offered()` and not cases:
   /demo, Tab completion of /window ops, agent, model, session and skill names.
   THEME value completion offers nothing although THEME has choices; probably
   a js gap worth reporting.
5. The eval terminal backend (`terminal.EvalTerminal`) is written against
   protocol v1 but has never been run. foot is built at `build-eval/foot`; its
   client `tools/eval-terminal` didn't exist yet. Try `--backend evalterm`.
6. `--against REV` runs the before-commit in the same process, so its CLI and
   REPL enumeration would read the wrong js. Make it run `run.py --commit REV
   --json` in a subprocess.

## Still owed after REPL Mark

- `docs/jsmark.md`: the spec copied in, plus the implementation notes above,
  the results format (for the dashboard) and what couldn't be built as written.
- Tests: `tests/test_jsmark_score.py` (pure arithmetic: geomean, void,
  noise, js_mark weights, reference keys) and `tests/test_jsmark_complete.py`
  (each mark's `gaps()` on its real listing must be empty; a fake listing
  with a missing case must report it). Then `just lint`.
- Record the reference: `just jsmark --record-reference` (all marks, 5 runs,
  profile full) on origin/integration code. Commit `bench/jsmark/reference.json`.
- Measure the spread over a few full runs and report it.
- Report to the owner: the scorecard, case counts, time per mark, the spread,
  which dials work, what couldn't be built as written, and the commands
  (`just jsmark --mark tool`; `just jsmark --test tool.read --target 400`;
  `just jsmark --commit B --against A`).
- Push and update the PR. Don't merge.

## Findings in js so far (for the owner's report)

- Ctrl-W (kill word) takes 1.5 s: it's also the window-key prefix, so js
  waits for a second key.
- Esc takes about 0.5–1.5 s to cancel a turn or close the ex line (the escape
  timeout).
- Resuming the deep chat (16 MB, 100x standard) takes 18 s alone and 55 s with
  three in parallel, almost all of it compaction.
- Tab completes only verbs, /set, /fset and paths: no agent, model, session,
  skill or /window op names, and no THEME values.
- `toolbox load` with an unknown name returns ok and loads every saved tool.
- A kernel cell that raises comes out "ok", not "error".
- `js init` with `--home` always initialises the home, so the project-init
  cases name the bench home through JS_HOME.
- No CLI way to rename or search chats (only /name in the REPL).
- `--refresh-model-catalog` fetches models.dev, a module constant, not a
  setting. The launcher redirects it to a stand-in.
