"""The one table of js's commands: what each is called, its help, the code it
runs and where it runs. `js NAME ...` in a shell and `/NAME ...` in the REPL
read it, and so do `js --help`, /help and both Tab completions.

A row names its code by module, imported only when the command runs, so
`js --help` and a plain `js` load none of it."""
from __future__ import annotations

import importlib
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import messages as msgs


@dataclass(frozen=True)
class Command:
    """One command. ``shell`` is the module under js whose `main(argv)` runs
    it, with its own parser. ``repl`` is `module.function` of what the REPL
    runs, where that is not the same `main` (`repl_shell_commands`):
    ``(arg, state, cfg)`` on the REPL's loop, where the live state is read
    and changed; what would hold up the screen (a program, a request, a
    picker) it leaves to the coroutine it returns, which waits for it off the
    loop. ``why`` says why the other side cannot run a command only one can."""

    usage: str
    doc: msgs.Message
    group: msgs.Message  # its heading in /help
    shell: str | None = None
    repl: str | None = None
    why: msgs.Message | None = None
    complete: str | None = None  # argument completion source (see replcomplete)
    turn_state: bool = False     # clears/rotates/compacts the live message list
    # Reads and changes no REPL state: runs with a ``state`` of None, as an
    # `on` handler of a run outside the REPL.
    stands_alone: bool = False
    # Acts on the chat of the window it is typed in: there it is called as
    # ``(arg, state, cfg, window)``.
    in_window: bool = False
    # Starts a run as js itself does: its ``main`` reads the .env files and
    # enters the jail (`cli.enter_run_directory`).
    starts_run: bool = False
    # In the REPL all that follows it is text: a word of it is no option for ``shell``.
    takes_text: bool = False
    # Answers for the chat it is typed in, and gets what that has (`js.repl_child`).
    of_chat: bool = False

    @property
    def in_shell(self) -> bool:
        return self.shell is not None

    @property
    def in_repl(self) -> bool:
        return self.repl is not None or self.why is None

    def main(self, argv: list[str]) -> int:
        """Run it as the shell does; its exit status."""
        return importlib.import_module(f"{__package__}.{self.shell}").main(argv)

    def handler(self) -> Callable[..., Any]:
        """What ``repl`` names."""
        module, name = self.repl.split(".")
        return getattr(importlib.import_module(f"{__package__}.{module}"), name)


# Under /help's headings, in the order they are shown.
COMMANDS: dict[str, Command] = {
    "alias": Command("alias [name [command]]", msgs.CMD_ALIAS, msgs.HELP_GROUP_SETTINGS,
                     repl="repl_commands._cmd_alias", why=msgs.WHY_REPL),
    "debug": Command("debug [on|off]", msgs.CMD_DEBUG, msgs.HELP_GROUP_SETTINGS,
                     repl="repl_settings_commands._cmd_debug", why=msgs.WHY_REPL),
    "echo": Command("echo [TEXT]", msgs.CMD_ECHO, msgs.HELP_GROUP_SETTINGS,
                    repl="repl_hook_commands._cmd_echo", why=msgs.WHY_REPL, stands_alone=True),
    "fset": Command("fset [NAME [value] | -NAME]", msgs.CMD_FSET, msgs.HELP_GROUP_SETTINGS,
                    repl="repl_settings_commands._cmd_fset", why=msgs.WHY_REPL, complete="fset"),
    "help": Command("help [COMMAND | set|fset NAME | on | window]", msgs.CMD_HELP, msgs.HELP_GROUP_SETTINGS,
                    shell="help_cli", repl="repl_commands._cmd_help"),
    "load": Command("load <file>", msgs.CMD_LOAD, msgs.HELP_GROUP_SETTINGS,
                    repl="repl_commands._cmd_load", why=msgs.WHY_REPL, complete="path"),
    "on": Command("on [[^]EVENT [\"PATTERN\"] command]", msgs.CMD_ON, msgs.HELP_GROUP_SETTINGS,
                  repl="repl_hook_commands._cmd_on", why=msgs.WHY_REPL, complete="events"),
    "save": Command("save [server]", msgs.CMD_SAVE, msgs.HELP_GROUP_SETTINGS,
                    repl="repl_settings_commands._cmd_save", why=msgs.WHY_REPL),
    "set": Command("set [NAME [value] | -NAME]", msgs.CMD_SET, msgs.HELP_GROUP_SETTINGS,
                   repl="repl_settings_commands.cmd_set", why=msgs.WHY_REPL, complete="set"),
    "xecho": Command("xecho [-b] [-w WINDOW | -v | -a] [-e SECONDS] [--] [TEXT]", msgs.CMD_XECHO, msgs.HELP_GROUP_SETTINGS,
                     repl="repl_hook_commands._cmd_xecho", why=msgs.WHY_REPL, stands_alone=True),
    "auth": Command("auth login|logout|list|models [...]", msgs.COMMAND_AUTH, msgs.HELP_GROUP_MODEL,
                    shell="auth_cli", repl="repl_shell_commands.auth"),
    "providers": Command("providers [--json]", msgs.PROVIDERS_DESCRIPTION, msgs.HELP_GROUP_MODEL, shell="providers_cli"),
    "models": Command("models [names | WORD...] [--json]", msgs.COMMAND_MODELS, msgs.HELP_GROUP_MODEL,
                      shell="models_cli", of_chat=True),
    "model": Command("model [[provider/]name | list [N] | refresh]", msgs.CMD_MODEL, msgs.HELP_GROUP_MODEL,
                     repl="repl_model_commands._cmd_model", why=msgs.WHY_REPL, complete="models", in_window=True),
    "compact": Command("compact [-m model] [focus] | auto on|off", msgs.CMD_COMPACT, msgs.HELP_GROUP_CHAT,
                       repl="repl_session_commands._cmd_compact", why=msgs.WHY_COMPACT,
                       turn_state=True, in_window=True),
    "copy": Command("copy [N]", msgs.CMD_COPY, msgs.HELP_GROUP_CHAT,
                    repl="repl_session_commands._cmd_copy", why=msgs.WHY_REPL, in_window=True),
    "name": Command("name [title]", msgs.CMD_NAME, msgs.HELP_GROUP_CHAT,
                    repl="repl_session_commands._cmd_name", why=msgs.WHY_REPL, stands_alone=True),
    "new": Command("new", msgs.CMD_NEW, msgs.HELP_GROUP_CHAT,
                   repl="repl_session_commands._cmd_new", why=msgs.WHY_REPL, turn_state=True),
    "quit": Command("quit [note]", msgs.CMD_QUIT, msgs.HELP_GROUP_CHAT,
                    repl="repl_session_commands._cmd_quit", why=msgs.WHY_REPL),
    "sessions": Command("sessions [WORD... | search [WORD...] | show NAME | rename NAME TITLE]", msgs.COMMAND_SESSIONS,
                        msgs.HELP_GROUP_CHAT, shell="sessions_cli", repl="repl_session_commands.cmd_sessions",
                        turn_state=True),
    "stats": Command("stats", msgs.CMD_STATS, msgs.HELP_GROUP_CHAT,
                     repl="repl_session_commands._cmd_stats", why=msgs.WHY_REPL,
                     stands_alone=True, in_window=True),
    "view": Command("view [N]", msgs.CMD_VIEW, msgs.HELP_GROUP_CHAT,
                    repl="repl_session_commands._cmd_view", why=msgs.WHY_REPL, in_window=True),
    "agent": Command("agent [NAME | prompt]", msgs.CMD_AGENT, msgs.HELP_GROUP_AGENT,
                     repl="repl_window_commands._cmd_agent", why=msgs.WHY_REPL, complete="agents"),
    "agents": Command("agents [FILTER | show NAME | new NAME] [options]", msgs.COMMAND_AGENTS, msgs.HELP_GROUP_AGENT,
                      shell="agents_cli", of_chat=True),
    "bench": Command("bench AGENT[:PICK]... [options]", msgs.COMMAND_BENCH, msgs.HELP_GROUP_AGENT,
                     shell="bench", starts_run=True, of_chat=True),
    "expand": Command("expand [FILE]... [options]", msgs.COMMAND_EXPAND, msgs.HELP_GROUP_AGENT,
                      shell="expand_cli", starts_run=True, of_chat=True),
    "skill": Command("skill [name [request]]", msgs.CMD_SKILL, msgs.HELP_GROUP_AGENT,
                     repl="repl_agent_commands._cmd_skill", why=msgs.WHY_REPL),
    "tools": Command("tools [verb [NAME...]]", msgs.CMD_TOOLS, msgs.HELP_GROUP_AGENT,
                     repl="repl_agent_commands._cmd_tools", why=msgs.WHY_REPL),
    "board": Command("board [WHICH] [options]", msgs.COMMAND_BOARD, msgs.HELP_GROUP_JOBS, shell="board_cli"),
    "cancel": Command("cancel [id | queued]", msgs.CMD_CANCEL, msgs.HELP_GROUP_JOBS,
                      repl="repl_job_commands._cmd_cancel", why=msgs.WHY_REPL),
    "demo": Command("demo [group]...", msgs.COMMAND_DEMO, msgs.HELP_GROUP_JOBS,
                    shell="demo_cli", repl="repl_window_commands._cmd_demo", complete="demo"),
    "fold": Command("fold [open|close]", msgs.CMD_FOLD, msgs.HELP_GROUP_JOBS,
                    repl="repl_window_commands._cmd_fold", why=msgs.WHY_REPL),
    "jobs": Command("jobs [op [handle [text]]]", msgs.CMD_JOBS, msgs.HELP_GROUP_JOBS,
                    repl="repl_job_commands._cmd_jobs", why=msgs.WHY_REPL),
    "say": Command("say [TARGET] TEXT [options]", msgs.COMMAND_SAY, msgs.HELP_GROUP_JOBS, shell="say_cli",
                   repl="repl_session_commands.cmd_say", takes_text=True, in_window=True),
    "window": Command("window [op [arg]]...", msgs.CMD_WINDOW, msgs.HELP_GROUP_JOBS,
                      repl="repl_window_commands._cmd_window", why=msgs.WHY_REPL),
    "cd": Command("cd [dir]", msgs.CMD_CD, msgs.HELP_GROUP_FILES,
                  repl="repl_workspace_commands._cmd_cd", why=msgs.WHY_REPL, complete="path", turn_state=True),
    "commit": Command("commit [DIR] [options]", msgs.COMMAND_COMMIT, msgs.HELP_GROUP_FILES,
                      shell="commit_cli", starts_run=True, of_chat=True),
    "exec": Command("exec <command>", msgs.CMD_EXEC, msgs.HELP_GROUP_FILES,
                    repl="repl_hook_commands._cmd_exec", why=msgs.WHY_REPL, complete="path", stands_alone=True),
    "jail": Command("jail add <path>[:ro|:rw] | drop <path>", msgs.CMD_JAIL, msgs.HELP_GROUP_FILES,
                    repl="repl_workspace_commands._cmd_jail", why=msgs.WHY_JAIL, complete="path"),
    "acp": Command("acp [options]", msgs.COMMAND_ACP, msgs.HELP_GROUP_UPKEEP,
                   shell="acp_cli", why=msgs.WHY_ACP, starts_run=True),
    "bump-deps": Command("bump-deps [options]", msgs.COMMAND_BUMP_DEPS, msgs.HELP_GROUP_UPKEEP, shell="bump_deps"),
    "cleanup": Command("cleanup [DIR]... [options]", msgs.COMMAND_CLEANUP, msgs.HELP_GROUP_UPKEEP, shell="cleanup_cli"),
    "completions": Command("completions bash|zsh|fish", msgs.COMMAND_COMPLETIONS, msgs.HELP_GROUP_UPKEEP,
                           shell="shell_completion", why=msgs.WHY_COMPLETIONS),
    "generate": Command("generate --t2i|--tts|... [options]", msgs.COMMAND_GENERATE, msgs.HELP_GROUP_UPKEEP, shell="generate_cli"),
    "init": Command("init [options]", msgs.COMMAND_INIT, msgs.HELP_GROUP_UPKEEP, shell="init_cli"),
    "rotate": Command("rotate [AGE] [options]", msgs.COMMAND_ROTATE, msgs.HELP_GROUP_UPKEEP, shell="rotate_cli"),
    "schedule": Command("schedule [JOB] [options]", msgs.COMMAND_SCHEDULE, msgs.HELP_GROUP_UPKEEP,
                        shell="schedule_cli"),
}


def named(argv: list[str]) -> str | None:
    """The command `argv` runs: its first word when that names one."""
    return argv[0] if argv and argv[0] in COMMANDS else None


def asks_help(words: list[str]) -> bool:
    """Whether the words after a command's name ask for its help."""
    return words in (["--help"], ["-h"])


def run(name: str, argv: list[str]) -> int:
    """`js NAME ...` in a shell; its exit status."""
    command = COMMANDS[name]
    if command.in_shell:
        return command.main(argv)
    if asks_help(argv):
        print("\n".join(help_lines(name)))
    msgs.warn(command.why, name=name)
    return 0 if asks_help(argv) else 2


def help_lines(name: str) -> list[str]:
    """The help of a command with no parser: its usage and what it does."""
    command = COMMANDS[name]
    return [f"{msgs.ARGS_USAGE_PREFIX.words()} /{command.usage}", "", *textwrap.wrap(command.doc.words(), 78)]


def listing() -> str:
    """The shell's commands, one line each, as `js --help` and `--help-full` show them."""
    lines = [(name, command.doc.words()) for name, command in COMMANDS.items() if command.in_shell]
    lines.append(("COMMAND --help", msgs.COMMANDS_HELP.words()))
    width = max(len(name) for name, _summary in lines)
    rows = [msgs.COMMANDS_ROW.words(name=name.ljust(width), summary=summary) for name, summary in lines]
    return "\n".join([msgs.COMMANDS_HEADING.words(), *rows])
