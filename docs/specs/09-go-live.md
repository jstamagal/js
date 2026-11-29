# Getting today's work live

**State on 2026-11-29:** nothing is merged to main or installed. `~/js` is held on commit `90b58261`. The home `~/.js` is in the old layout.

## Why it is held

Current main (`origin/main`, c66e9146) moved the home to `etc/`, `lib/`, `var/` and shipped no migration. On the owner's home a fresh js saw no agents or sessions and exited on `unknown theme 'dark'`. A `git pull` in the live checkout caused it; the checkout was put back.

## What is written

| Branch | What |
|---|---|
| `integration` (PR #175) | fourteen branches merged; full suite 8,244 passed; independently reviewed, verdict "safe to make main" |
| in it | subagent display, redraw cost, long-chat speed, windows, subagent tree and `/agents`, subagent defaults, live settings, agent catalog, message wording, `js expand`, `js migrate`, colour spelling, tool-row states, setting choices |
| `agent-skills-clean` | eight stock skills documenting js for agents |
| `render-gallery` | the demo window, to be renamed `/demo` |
| `remove-harnessbench` | old benchmark deleted |
| `release` (in progress) | the three above joined to `integration`, plus the review's fixes |
| `fold-one`, `quiet-bookkeeping` (in progress) | Ctrl-O opens one block; an agent's lookups show as one row |

## Must be fixed before installing (from the review)

After a migration, any old-layout directory reappearing in the home, even an empty `~/.js/work`, stops every js start. On this machine that will happen:
- `~/.forge/AGENTS.md` tells agents to use `~/.js/work`;
- eight launchers in `~/.local/bin` write to `~/.js/logs`: `fastjs`, `apejs`, `benchrun`, `sweepjs`, `fastsweep`, `slowjs`, `strjs`, `reallyslowjs`.

The `release` branch is to make js tolerate that; the scripts and the forge file still need their paths changed.

## Steps

1. Review and merge `release` to main. `cd ~/js && git checkout main && git pull && just install`.
2. Stop everything that uses `~/.js`: js chats, agents in `~/.js/worktrees/*`, shells sitting inside it. Subagents die with their REPL, so wait for them.
3. `js migrate --dry-run | less`. The last line must not say a run would refuse. The dry run of the real home on 2026-11-29: 333 moves, 172 rewrites, 58 relinks, 0 blocked; full text in `~/Projects/js-home-migration/`.
4. `js migrate`. It only renames; `js migrate --revert` undoes it.
5. Point the eight launchers at `~/.js/var/log`.
6. `just sync` in each worktree still in use (their Python environments have the old path baked in).
7. Check: `js --list-agents`, `js --list-sessions --json`, resume a chat.

Do not run the old js after migrating; it recreates the old directories.
