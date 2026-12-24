# One table for `js` commands and `/commands`

**State:** built on branch `one-command-table`: the one table (`COMMANDS` in `js/commands.py`) and every command below but `js models`, which is another branch's; `--list-models` is still the flag. `/agents` is now `js agents`, so the subagent tree is `/jobs`, and `/session` is `/sessions search`.

## The rule

Any `js <command>` should correspond to a `/command` in the REPL, same words, same arguments, same help, same code. And the other way: what exists as a slash command should be reachable from the shell. A command that only makes sense on one side still exists by name on both and says why when typed in the wrong place.

Today there are two separate tables: `js/commands.py` for the shell and the REPL's slash commands (`js/repl_commands.py`). They become one, where each command says where it can run.

## Flags that are really commands

If a flag replaces the chat with a different job, it is a command. If it adjusts a chat, it stays a flag.

| Today | As a command |
|---|---|
| `--login`, `--logout`, `--list-logins` | `js auth login`, `js auth logout`, `js auth list` |
| `--list-models [TERM...]`, `--list-providers` | `js models [TERM...]`, `js providers` |
| `--list-agents`, `js init agent NAME` | `js agents`, `js agents new NAME`, `js agents show NAME` |
| `--list-sessions` | `js sessions`, with show, rename, search |
| `--bench AGENT` | `js bench AGENT` |
| `--commit` | `js commit` |
| `--acp` | `js acp` |

Stay flags: `-p`, `--agent`, `--model`, `-r`, `-C`, `--session`, `--json`, `--json-stream`, sampling. Per the repo's rule, replaced flags are removed, not kept as aliases.

## Windows

Window 1 is a window. `/agent NAME` means "set the agent of the window I am in"; `/window agent` is the same thing. Built: in window 1 `/agent NAME` starts a new chat with that agent. Not done: changing window 1's agent in the middle of a chat (a chat keeps the prompt it started with).

## Names decided

- `/demo` and `js demo` for the window that draws one of everything js renders (built as `/gallery`; "gallery" reads as media).
- `js expand` to evaluate and print a prompt.
