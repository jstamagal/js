# One table for `js` commands and `/commands`

**State:** agreed in principle. Not built, apart from `/agent` and `js expand`, `js migrate`, `js demo` on today's branches.

## The rule

Any `js <command>` should correspond to a `/command` in the REPL, same words, same arguments, same help, same code. And the other way: what exists as a slash command should be reachable from the shell. A command that only makes sense on one side still exists by name on both and says why when typed in the wrong place.

Today there are two separate tables: `js/commands.py` (shell: generate, init, rotate, cleanup, schedule) and the REPL's 47 slash commands. They become one, where each command says where it can run.

## Flags that are really commands

If a flag replaces the chat with a different job, it is a command. If it adjusts a chat, it stays a flag.

| Today | As a command |
|---|---|
| `--login`, `--logout`, `--list-logins` | `js auth login`, `js auth logout`, `js auth list` |
| `--list-models [PROVIDER]`, `--list-providers` | `js models [PROVIDER]`, `js providers` |
| `--list-agents`, `js init agent NAME` | `js agents`, `js agents new NAME`, `js agents show NAME` |
| `--list-sessions` | `js sessions`, with show, rename, search |
| `--bench AGENT` | `js bench AGENT` |
| `--commit` | `js commit` |
| `--acp` | `js acp` |
| `--migrate-config` | Proposed under `js migrate`. Today the flag converts legacy TOML to jsrc. The existing `js migrate [DIR]` handles layout migration. How the command would select config conversion is open. |

Stay flags: `-p`, `--agent`, `--model`, `-r`, `-C`, `--session`, `--json`, `--json-stream`, sampling. Per the repo's rule, replaced flags are removed, not kept as aliases.

## Windows

Window 1 is a window. `/agent NAME` means "set the agent of the window I am in"; `/window agent` is the same thing. On the old code `/agent` did not exist and the message pointing to it was false. On `integration`, `/agent NAME` exists and in window 1 starts a new chat with that agent. Not done: changing window 1's agent in the middle of a chat (a chat keeps the prompt it started with).

## Names decided

- `/demo` and `js demo` for the window that draws one of everything js renders (built as `/gallery`; "gallery" reads as media).
- `js expand` to evaluate and print a prompt.
