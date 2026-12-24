# envctx: the environment reminder

`tools/envctx.c` is one file that is both a POSIX shell script and a C program. It prints a dense block of facts about the machine, repository and session, which the default agents put in their prompt. Run it as `sh tools/envctx.c`.

## How it is built and run

- **The polyglot trick.** `#if 0` hides the shell half from the C compiler, and `: <<'//'` turns the header comment into a heredoc that sh ignores.
- **The shell half:**
  1. Sets `JS_HOME` (default `~/.js`).
  2. Sets `JS_SECRET_PATTERNS` if it is unset: `$JS_HOME/etc/secret-patterns` when that exists, else `<dir of $0>/../defaults/etc/secret-patterns`.
  3. Compiles the C half with `${CC:-cc} -O2 -x c "$0"` into `${ENVCTX_BIN:-$JS_HOME/var/cache/envctx.bin}`, atomically through a temp name and `mv`.
  4. `exec`s the binary.
- **Rebuilds happen only when** the binary is missing, or `envctx.c` is newer than it (`-nt`). A different `CC` does not trigger a rebuild.
  - All checkouts and worktrees share one binary, so a worktree whose `envctx.c` is *older* but different runs the other checkout's build. After editing envctx in a worktree, delete `$JS_HOME/var/cache/envctx.bin`, or `touch tools/envctx.c`.
  - Compiler errors are discarded. The only message is `envctx: build failed`. To see the real error, run `cc -x c tools/envctx.c -o /tmp/e`.
- **Tool versions are cached** in `$JS_HOME/var/cache/envctx.tools.<hash>`, keyed by each tool's path, mtime and size.
- **Cost, measured on a 32-core desktop:** about 5 ms warm, about 15 ms when the tool-version cache misses, about 0.25 s for a rebuild. Inside js, add one `sh -c` from prompt expansion.

## How it gets into the prompt

`defaults/etc/agents/defaultagent/02-env.md` holds:

````
<js-reminder welcome-to="!{sh hostname}">
```!sh
ENVCTX_SKIP=js sh "$JS_ROOT/tools/envctx.c"
```
</js-reminder>
````

- **The slim agent.** `defaults/etc/agents/slim/02-env.md` is the same, except it runs `ENVCTX_HIST=0 sh "$JS_ROOT/tools/envctx.c"`, which leaves out shell history.
- **The wrapper.** `<js-reminder>` and `welcome-to` come from this prompt file. envctx prints neither.
- **The fence.** A ` ```!sh ` fence is inline code, run as `sh -c body` by `js/promptexpand.py`. Expansion is single-pass, and inline code runs only while `INLINE_CODE` is on (the default). The time limit is `INLINE_CODE_TIMEOUT`.
- **What js exports first** (`js/persona.py`): `JS_ROOT` (the checkout holding the `js` package and `tools/`), `JS_SHELL` (the resolved `SHELL_PROGRAM`), `JS_HOME`, `JS_WORK` and `JS_SECRET_PATTERNS`.
- **Why the file is named `02-env.md`.** Files named `*-env.md` are the env kind, and are skipped by `--no-env`, `--chat`, `--you-are` and `--system-prompt-file`. Those runs also export `JS_NOENV=1`, and envctx then prints nothing, wherever it is called from.

## What it prints

```
ENV 2026-11-29 11:49 EST host=devbox up=0d5h
os=CachyOS arch=x86_64 kern=7.4.0-rc4-1-cachyos-rc init=systemd
cpu=32x AMD Ryzen 9 9950X load=1.01 mem=79G/93G avail disk=334G/1.8T free
user=dev shell=/usr/bin/bash pkg=pacman,nix,brew mode=repl
cwd=~/js entries=9f/12d proj=python:pyproject,uv,just,venv
git branch=main <-origin/main clean remote=github.com/jstamagal/js
last_commit=c66e9146 "bench: …" (2 hours ago, John Stamagal)
tools: cc=16 docker=29.10.1 fd=10.5.0 git=2.56.1 go=1.27.4 jq=1.8.2 just=1.59.0 node=22.23.5 python3=3.15.2 rg=15.2.0 rustc=1.99.158 uv=0.13.9
recent_shell(scrubbed, oldest first):
  -30m cd js
  -6m nvim coder/01-prompt.md
```

Each line, in order:

1. `ENV <date time zone> host= up=`
2. `os= arch= kern= init=`. init is one of `systemd`, `runit`, `openrc`, `smf`, `sysvinit` or `?`.
3. `cpu=<N>x <model> load=<1m> mem=<avail>/<total> avail disk=<free>/<total> free`. Disk is measured at the cwd.
4. `user= shell=` (`$JS_SHELL`, else `$SHELL`) `pkg=` (the package managers present). Optional fields follow:
   - `mode=$JS_MODE`
   - `confined=<dir>`, under `-C`
   - `venv=`
   - `container=docker`
   - `wsl=1`
   - `ssh=1`
5. `cwd= [repo_root=] entries=<files>f/<dirs>d [proj=…]`. Dotfiles are not counted. Project tags come from marker files in the cwd: pyproject, uv.lock, package.json and its lockfiles, Cargo.toml, go.mod, CMakeLists.txt, Makefile, justfile, Dockerfile, compose files, .venv and flake.nix.
6. `git branch= [<-upstream] [+ahead -behind] dirty=…|clean`, plus `CONFLICTS=`, `staged=`, `stash=`, `unmerged=`, `remote=` and `STATE=merging|rebasing|bisecting` when they apply. Outside a repository the line is `git=not-a-repo`.
7. `last_commit=<hash> "<subject>" (<age>, <author>)`
8. `tools:` followed by the versions of cc, docker, fd, git, go, jq, just, node, python3, rg, rustc and uv, for whichever are on PATH.
9. `recent_shell(scrubbed, oldest first):` followed by `  <age> <command>` lines. A line ends in ` -` when there is no history.
10. Under `js -C DIR` only: `rule: confined to DIR (js -C): …`.

## How `mode=` is decided

`mode=` is **only** the `JS_MODE` environment variable, printed verbatim. No process inspection is involved. js sets it in two places:

| Value | Set by | Covers |
|---|---|---|
| `repl` | `js/repl.py` `start_repl` | the interactive REPL |
| `headless` | `js/cli.py` `_run_headless` | `-p`, piped stdin, `-f`, agent exchanges |

- When `JS_MODE` is unset, the field is absent. That happens under ACP, `--bench`, `--commit`, or when envctx is run by hand.
- There is no `oneshot` or `-p` value. One-shot runs are `mode=headless`.
- The variable is process-global and never cleared. Subagents and windows started from a REPL therefore also print `mode=repl`, even when the subagent itself runs headless work.
- A prompt that should behave differently in one-shot runs should key on `mode=headless`.

## Inputs

| Variable | Effect |
|---|---|
| `ENVCTX_HIST=n` | Number of history lines, default 5, clamped to 0..12. `0` (or a non-number) removes the block |
| `ENVCTX_SKIP=a,b` | Leave out history entries whose first word's basename is listed. The stock prompt passes `js` |
| `ENVCTX_BIN`, `CC` | Where the binary lives; which compiler builds it |
| `JS_NOENV` | `1`/`true`/`on`/`yes`: print nothing |
| `JS_MODE`, `JS_SHELL`, `JS_JAIL`, `JS_HOME` | the `mode=`, `shell=`, `confined=`/`rule:` fields; the cache location |
| `JS_SECRET_PATTERNS` | Required. Without it envctx exits 1 with `envctx: JS_SECRET_PATTERNS: not set` |
| `HISTFILE`, `SHELL` | Which history file is read |

**Keeping shell history out:** `js -i` / `--no-shell-history` sets `ENVCTX_HIST=0` for the run. Export `ENVCTX_HIST=0` to make that permanent.

## History and scrubbing

**Which file is read.** `$HISTFILE` if it is a file. Otherwise the file is chosen by `$SHELL`'s basename: `~/.zsh_history`, `~/.bash_history`, fish's `fish_history`, else `~/.<sh>_history`.

**How it is parsed.** Only the last 64 KiB is read. zsh extended, fish and bash formats are understood, and consecutive duplicates are dropped. Only zsh extended history has timestamps, so bash entries never show an age.

**What is left out**
- envctx itself, and any command containing `envctx`
- `ENVCTX_SKIP` names
- commands whose first word is the basename of one of up to 8 ancestor processes, except `$SHELL`'s own basename. Under js this hides `python3 …`, and wrappers like `uv` or `tmux`, from the history.

**What the scrubber replaces.** It runs on history, the git remote and the commit subject. `$HOME` is folded to `~` first, then:
- `KEY=value` where the key looks secret (password, token, apikey, auth, session, cookie, …) becomes `KEY=<redacted>`
- known key prefixes from `secret-patterns` become `<key:PREFIX..>`
- emails become `<email>`
- URL userinfo becomes `<user:pw>@`
- public IPv4 addresses become `<ip>`; private ranges are kept
- phone numbers become `<phone>`
- high-entropy tokens of 32–40 characters or more, containing a digit, become `<secret:Nb>`

**Known flaw.** The `$HOME` fold in the scrubber does not check for a path boundary, so `/home/u2/x` becomes `~2/x`.

## Changing envctx

- Edit `tools/envctx.c` and test it with `sh tools/envctx.c` from the checkout, setting `JS_MODE=headless` or `JS_MODE=repl` to see that field.
- Make sure the build is fresh: delete `$JS_HOME/var/cache/envctx.bin` if the source mtime might not be newer.
- Keep the shell half POSIX `sh`. The shell half is what lets `sh envctx.c` work.
- The only stock callers are `defaults/etc/agents/defaultagent/02-env.md` and `defaults/etc/agents/slim/02-env.md`.
