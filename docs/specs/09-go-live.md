# Getting today's work live

Historical deployment checklist. For the current procedure, see [Moving a home](../configuration-and-sessions.md#moving-a-home-of-the-layout-before-js-migrate).

**State before consolidation on 2026-11-29:** nothing is merged to main or installed. `~/js` is held on commit `90b58261`. The home `~/.js` is in the old layout.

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

1. Review and merge `release` to main on the remote.
2. Wait for active agents to finish. With the owner's go, stop the js chats
   and any remaining processes using `~/.js`, and leave shells outside it.
   Only then update the live checkout with
   `cd ~/js && git checkout main && git pull && just install`.
3. `js migrate --dry-run | less`. Read the full output for refusals and active js processes before applying. The external-path report can follow a refusal even when the dry run exits successfully. The archived November 29 run reported zero blocked moves and an active js process. Run a fresh check after stopping the chats.
4. `js migrate` moves the selected home to the new layout. `js migrate DIR`
   targets the project's `.js/` when DIR names a project or its layer.
   Along with moves, migration creates directories and links, sets conflicting
   entries aside in its journal, relinks symlinks, and rewrites recognized
   paths in configuration, saved tools, workspace records and Git worktree
   pointers. It also updates paths in the home session index. The dry run
   shows the planned operations and reports items left for manual attention.
   `js migrate --revert` uses the newest unreverted journal for that layer and
   attempts to undo its steps in reverse. Occupied paths and edited rewrites
   can be left in place, with reported leftovers and a nonzero exit. Revert
   covers journaled layout changes only.
5. Point the eight launchers at `~/.js/var/log` and fix the old workspace path
   in `~/.forge/AGENTS.md`.
6. `just sync` in each worktree still in use (their Python environments have the old path baked in).
7. Check: `js --list-agents`, `js --list-sessions --json`, resume a chat.

The separate `js --migrate-config` flag converts a legacy home
`config.toml` to `jsrc` and refuses to overwrite an existing `jsrc`.

Do not run the old js after migrating; it recreates the old directories.
