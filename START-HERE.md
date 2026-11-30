# START HERE: state of the js work, 2026-11-29

Historical handoff from before the release merge. The holds, branch names, and PR states below describe that point in time. Current migration instructions are in [Configuration and sessions](docs/configuration-and-sessions.md#moving-a-home-of-the-layout-before-js-migrate).

## Do not

- Do not pull, merge or `just install` in `~/js` while any js agent is
  running. `~/js` is held at commit `90b58261` on purpose: `origin/main` has
  the new home layout (`etc/`, `lib/`, `var/`) and the real home has not been
  migrated, so a js started from newer code finds no agents or sessions.
- Do not run anything against the real `~/.js`. Unset `JS_HOME` and use a
  temporary `--home`.
- Never use or mention `bench/harness` / `just harnessbench`. It is removed.

## Open pull requests (jstamagal/js)

| PR | Branch | Into | What |
|---|---|---|---|
| #175 | integration | main | fourteen fix branches joined; suite 8,244 passed; reviewed once by an agent, five findings |
| #176 | eval-dashboard | main | dashboard for the benchmark |
| #182 | agent-skills-clean | main | eight `js-*` skills in `defaults/skills/`; only 2 of 57 files read by a reviewer |
| #183 | render-gallery | main | `/demo` and `js demo` |
| #184 | remove-harnessbench | integration | deletes `bench/harness` |
| #185 | specs | integration | `docs/specs/`, plus this file and `ORCHESTRATOR.md` |
| #186 | fold-one | integration | Ctrl-O opens one block; edits a `bench/harness` file that #184 deletes, take the deletion |

#166 to #174 and #177 to #181 were closed as duplicates of #175.

## Work that was still running when this was written

Each is a subagent of the chat `repl-2026-11-29-11-19` (project
`-home-ronald-rump-js`). Subagents die when that chat's js exits. Their files
stay on disk in the worktree, and each can be continued with the `task` tool
and `session_id`.

| Job | Worktree under `~/.js/worktrees/` | Session | State when written |
|---|---|---|---|
| release: skills, demo and harness removal merged onto integration, plus fixes for the five review findings; will push and open a PR | `js-release` | `coder-23` | 7 commits, 7 files uncommitted |
| quiet lookups: `task list`/`poll` as one row; duplicate-draw bug | `js-quiet-bookkeeping` | `coder-22` | no commits, 14 files uncommitted |
| benchmark (`bench/jsmark`, `just jsmark`): Tool Mark has 46 tests, 335 cases; REPL Mark not written | `js-jsmark` | `coder-20` | 1 commit, 5 files uncommitted |

When each one finishes: read its diff, run its tests, then push and open its
pull request. When the release PR exists, #175, #182, #183 and #184 are
duplicates of it and get closed with a note, branches kept.

## The five review findings on integration (release is fixing them)

1. A stray old-layout directory (for example `~/.js/work`) in a migrated home
   stops every js start. `~/.forge/AGENTS.md` and the launchers `fastjs apejs
   benchrun sweepjs fastsweep slowjs strjs reallyslowjs` in `~/.local/bin`
   name old paths and will cause it.
2. A dry run of a half-finished migration double-counts.
3. Migration rewrites `*.log` and `memory/` records.
4. `/agent` and `/wipe` drop `-m`, `--extra` and `--preset`.
5. `js expand FILE` drops the final newline.

## Going live (needs the owner's go, with no agent running)

Before the pull, remove the untracked copies of `START-HERE.md` and
`ORCHESTRATOR.md` from `~/js` (the pull brings the tracked ones). Steps are in
`docs/specs/09-go-live.md`: merge release to main, wait for active agents
to finish and stop the chats and other processes using `~/.js`, then pull
and `just install` in `~/js`. Run `js migrate --dry-run` then `js migrate`,
fix the eight launchers
and `~/.forge/AGENTS.md`, `just sync` in the worktrees.

## Not built, specified in `docs/specs/`

01 Handlebars prompt syntax · prompts per model family · short model names ·
`subagents-outlive-the-repl.md` · `ORCHESTRATOR.md` · the
every-function benchmark (220 files, 4,226 functions, one number each; write
the case format first) · one command table · code-block width and padding ·
scroll keys while reading back.

## Not in any pull request

- `~/Repos/foot`, branch `eval-terminal`: the terminal an agent can drive.
  No fork exists to push it to.
- `~/.local/bin/bench_read.py`: times js's real `read` in 56 configurations
  at three sizes; the proof for what a per-tool benchmark looks like.
- Home setup: agent `newjs`, `~/.js/etc/custom/*.md`, the six
  `~/.js/agents/subagents/*` workers, theme `dark-soft`.
