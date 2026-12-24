"""The js command line: the parser that defines it, an argv read the way that
parser reads it, and the words that give an option a value.

Everything here that knows which options take a value asks the parser."""
from __future__ import annotations

import argparse
import copy
import functools
import re
import sys
from collections.abc import Collection
from dataclasses import dataclass, fields
from typing import Any

from . import commands, messages as msgs, paths, sampling as sampling_mod


class _ShortHelpAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser._print_message(msgs.SHORT_HELP.words(commands=commands.listing()), sys.stdout)
        parser.exit()


class _JoinedWordsAction(argparse.Action):
    """An option that takes any number of words and stores them as one
    space-joined string: "" when it is given none."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, " ".join(values))


class _HelpFormatter(msgs._HelpFormatter, argparse.RawDescriptionHelpFormatter):
    """The js help, its closing list of commands laid out as written."""


# A numbered -p or -f (`-p1 TEXT`, `-f0 FILE`): the number is where the piece
# goes in the message, lowest first; the same number keeps the order given.
PIECE = re.compile(r"-([pf])(\d+)")


@dataclass(frozen=True)
class Piece:
    """One numbered -p (``kind`` "p": text, "-" for stdin) or -f (``kind``
    "f": a file, "-" for stdin's bytes)."""

    kind: str
    order: int
    value: str


def take_pieces(argv: list[str]) -> tuple[list[str], list[Piece]]:
    """``argv`` without its numbered -p and -f words and their values, and
    those pieces sorted by number. Raises ValueError for a -fN with no file."""
    rest: list[str] = []
    pieces: list[Piece] = []
    index = 0
    while index < len(argv):
        word = argv[index]
        if word == "--":
            rest += argv[index:]
            break
        found = PIECE.fullmatch(word)
        if found is None:
            rest.append(word)
            index += 1
            continue
        kind, order = found.group(1), int(found.group(2))
        following = argv[index + 1] if index + 1 < len(argv) else None
        if following is not None and (following == "-" or not following.startswith("-")):
            value, index = following, index + 2
        elif kind == "p":
            # Like -p alone: the text is stdin.
            value, index = "-", index + 1
        else:
            raise ValueError(msgs.PIECE_NEEDS_FILE.text(option=word))
        pieces.append(Piece(kind, order, value))
    return rest, sorted(pieces, key=lambda piece: piece.order)


@functools.cache
def parser() -> argparse.ArgumentParser:
    """The parser that defines the js command line, built once."""
    js = msgs.ArgumentParser(add_help=False, allow_abbrev=False, formatter_class=_HelpFormatter,
                             epilog=commands.listing())
    groups = {name: js.add_argument_group(name) for name in (
        'RUNNING',
        'PROMPT',
        'WHAT THE MODEL GETS',
        'SAMPLING',
        'SESSIONS',
        'CONFIG',
        'OUTPUT & DEBUG',
        'MODELS & LOGINS',
        'MODES',
    )}
    groups['RUNNING'].add_argument("-h", "--help", action=_ShortHelpAction, nargs=0, help=msgs.OPT_HELP.words())
    groups['RUNNING'].add_argument("--help-full", action="help", help=msgs.OPT_HELP_FULL.words())
    groups['PROMPT'].add_argument("-p", "--prompt", nargs="?", const="-", help=msgs.OPT_PROMPT.words())
    groups['PROMPT'].add_argument("-lp", dest="last_prompt", nargs="?", const="-", metavar="PROMPT",
                                  help=msgs.OPT_LAST_PROMPT.words())
    groups['PROMPT'].add_argument("-f", "--file", dest="files", action="append", default=[], metavar="PATH", help=msgs.OPT_FILE.words())
    groups['RUNNING'].add_argument("-a", "--agent", help=msgs.OPT_AGENT.words())
    groups['RUNNING'].add_argument("-m", "--model", help=msgs.OPT_MODEL.words())
    groups['RUNNING'].add_argument("-u", "--url", dest="url", metavar="SPEC",
                        help=msgs.OPT_URL.words())
    groups['RUNNING'].add_argument("-C", dest="cd", metavar="DIR", help=msgs.OPT_CD.words())
    groups['OUTPUT & DEBUG'].add_argument("--debug", action="store_true", help=msgs.OPT_DEBUG.words())
    groups['OUTPUT & DEBUG'].add_argument("-d", dest="ignored", action="store_true", help=msgs.OPT_IGNORED.words())
    groups['OUTPUT & DEBUG'].add_argument("--debug-file", dest="debug_file", metavar="PATH", help=msgs.OPT_DEBUG_FILE.words())
    session_group = groups["SESSIONS"].add_mutually_exclusive_group()
    session_group.add_argument("-s", "--session", nargs="?", const="", metavar="NAME", help=msgs.OPT_SESSION.words())
    session_group.add_argument("--session-key", metavar="KEY", help=msgs.OPT_SESSION_KEY.words())
    groups['SESSIONS'].add_argument("-n", "--no-save", action="store_true", help=msgs.OPT_NO_SAVE.words())
    groups['OUTPUT & DEBUG'].add_argument("-q", "--quiet", action="store_true", help=msgs.OPT_QUIET.words())
    groups['SAMPLING'].add_argument("-r", "--reasoning", help=msgs.OPT_REASONING.words())
    groups['RUNNING'].add_argument("--max-out", dest="max_out", type=int, help=msgs.OPT_MAX_OUT.words())
    groups['RUNNING'].add_argument("--cap", action="append", metavar="TIME|TOKENS", help=msgs.OPT_CAP.words())
    groups['SAMPLING'].add_argument("--template-kwargs", dest="template_kwargs", metavar="KEY=VALUE[,...]",
                        help=msgs.OPT_TEMPLATE_KWARGS.words())
    for field in sampling_mod.SAMPLING_FIELDS:
        groups['SAMPLING'].add_argument("--" + field.replace("_", "-"), dest=field, metavar="VALUE",
                            help=msgs.OPT_SETTING_FLAG.words(setting=field.upper()))
    prompt_group = groups["WHAT THE MODEL GETS"].add_mutually_exclusive_group()
    prompt_group.add_argument('--system-prompt-file', metavar='PATH',
                              help=msgs.OPT_SYSTEM_PROMPT_FILE.words())
    prompt_group.add_argument('--system-prompt', metavar='TEXT',
                              help=msgs.OPT_SYSTEM_PROMPT.words())
    prompt_group.add_argument('--you-are', nargs='?', const='', metavar='TEXT',
                              help=msgs.OPT_YOU_ARE.words())
    groups['WHAT THE MODEL GETS'].add_argument('--append-system-prompt', action='append', default=[], metavar='TEXT',
                        help=msgs.OPT_APPEND_SYSTEM_PROMPT.words())
    groups['WHAT THE MODEL GETS'].add_argument('--no-env', action='store_true', help=msgs.OPT_NO_ENV.words())
    groups['WHAT THE MODEL GETS'].add_argument('--chat', action='store_true', help=msgs.OPT_CHAT.words())
    tools_group = groups["WHAT THE MODEL GETS"].add_mutually_exclusive_group()
    tools_group.add_argument('--tools', metavar='LIST', help=msgs.OPT_TOOLS.words())
    tools_group.add_argument('--no-tools', action='store_true', help=msgs.OPT_NO_TOOLS.words())
    pi_group = groups["WHAT THE MODEL GETS"].add_mutually_exclusive_group()
    pi_group.add_argument('--pi', action='store_true', help=msgs.OPT_PI.words())
    pi_group.add_argument('--pi-strict', action='store_true', help=msgs.OPT_PI_STRICT.words())
    groups['WHAT THE MODEL GETS'].add_argument('--no-agents-md', action='store_true', help=msgs.OPT_NO_AGENTS_MD.words())
    groups['WHAT THE MODEL GETS'].add_argument('--no-skills', action='store_true', help=msgs.OPT_NO_SKILLS.words())
    groups['WHAT THE MODEL GETS'].add_argument('--no-mcp', action='store_true', help=msgs.OPT_NO_MCP.words())
    groups['WHAT THE MODEL GETS'].add_argument('--bare', action='store_true', help=msgs.OPT_BARE.words())
    groups['MODES'].add_argument('--verify', nargs='?', const='', metavar='AGENT', help=msgs.OPT_VERIFY.words())
    groups['MODES'].add_argument("--loop", nargs="?", const="", metavar="N|NM|NH", help=msgs.OPT_LOOP.words())
    groups['MODES'].add_argument("--lock", action="store_true", help=msgs.OPT_LOCK.words())
    groups['OUTPUT & DEBUG'].add_argument("--stats-json", dest="stats_json", metavar="PATH", help=msgs.OPT_STATS_JSON.words())
    groups['OUTPUT & DEBUG'].add_argument("--stats-csv", dest="stats_csv", metavar="PATH", help=msgs.OPT_STATS_CSV.words())
    groups['CONFIG'].add_argument("--home", metavar="DIR", help=msgs.OPT_HOME.words())
    groups['CONFIG'].add_argument("--extra", dest="extras", action="append", default=[], metavar="KEY=VALUE",
                        help=msgs.OPT_EXTRA.words())
    groups['CONFIG'].add_argument("--preset", dest="presets", action="append", default=[], metavar="NAME[,NAME...]",
                        help=msgs.OPT_PRESET.words())
    groups['CONFIG'].add_argument("--no-local-config", action="store_true", help=msgs.OPT_NO_LOCAL_CONFIG.words())
    groups['CONFIG'].add_argument("--no-global-config", action="store_true", help=msgs.OPT_NO_GLOBAL_CONFIG.words())
    isolate_group = groups['CONFIG'].add_mutually_exclusive_group()
    isolate_group.add_argument("--isolate", action="store_true", help=msgs.OPT_ISOLATE.words())
    isolate_group.add_argument("--no-isolate", action="store_true", help=msgs.OPT_NO_ISOLATE.words())
    groups['SESSIONS'].add_argument("--last", action="store_true", help=msgs.OPT_LAST.words())
    groups['OUTPUT & DEBUG'].add_argument("--json", action="store_true", help=msgs.OPT_JSON.words())
    groups['OUTPUT & DEBUG'].add_argument("--json-stream", action="store_true", help=msgs.OPT_JSON_STREAM.words())
    groups['MODELS & LOGINS'].add_argument("--list-models", nargs="*", const="", action=_JoinedWordsAction, metavar="TERM", help=msgs.OPT_LIST_MODELS.words())
    groups['MODELS & LOGINS'].add_argument("--refresh-model-catalog", action="store_true", help=msgs.OPT_REFRESH_MODEL_CATALOG.words())
    groups['MODES'].add_argument("--compact", metavar="SESSION", help=msgs.OPT_COMPACT.words())
    groups['WHAT THE MODEL GETS'].add_argument("--im-a-pussy", dest="im_a_pussy", action="store_true",
                        help=msgs.OPT_IM_A_PUSSY.words())
    groups['WHAT THE MODEL GETS'].add_argument("-i", "--no-shell-history", dest="no_shell_history", action="store_true",
                        help=msgs.OPT_NO_SHELL_HISTORY.words())
    # What `js bench` and `js commit` give a run; their own parsers set them.
    js.set_defaults(bench=None, commit=False)
    return js


def borrow(other: argparse._ActionsContainer, *dests: str) -> None:
    """Give another command's parser, or a group of it, the js options that set ``dests``, in
    that order: the same strings, help and exclusions."""
    exclusive = {action: group for group in parser()._mutually_exclusive_groups for action in group._group_actions}
    made: dict[object, argparse._MutuallyExclusiveGroup] = {}
    for dest in dests:
        action = next(action for action in parser()._actions if action.dest == dest)
        group = exclusive.get(action)
        if group is not None and group not in made:
            made[group] = other.add_mutually_exclusive_group()
        made.get(group, other)._add_action(copy.copy(action))


def run_parser(name: str, description: str, dests: Collection[str]) -> argparse.ArgumentParser:
    """The parser of `js NAME`, a command that starts a run: the js options
    that set ``dests``, each under its js heading."""
    made = msgs.ArgumentParser(prog=f"js {name}", allow_abbrev=False, description=description,
                               usage=f"js {commands.COMMANDS[name].usage}")
    for group in parser()._action_groups:
        wanted = [action.dest for action in group._group_actions if action.dest in dests]
        if wanted:
            borrow(made.add_argument_group(group.title), *wanted)
    return made


def parse_run(own: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """``argv`` as ``own``, js's parser or a `run_parser`, reads it, with
    js's default for each js option it does not have."""
    refuse_glued_short_options(own, argv)
    flags = {word.partition("=")[0] for word in argv[:argv.index("--") if "--" in argv else len(argv)]}
    if {"--json", "--json-stream"} <= flags:
        own.error(msgs.JSON_FLAGS_EXCLUSIVE.words())
    args = own.parse_args(argv)
    if own is not parser():
        for dest, value in vars(parser().parse_args([])).items():
            if not hasattr(args, dest):
                setattr(args, dest, value)
    return args


_NEGATIVE_NUMBER = re.compile(r"-\d+|-\d*\.\d+")


def refuse_glued_short_options(own: argparse.ArgumentParser, argv: list[str]) -> None:
    """Exit 2 on a single-dash word that is not a defined option. argparse reads
    one as the short option its first letters name, with the rest glued on as
    the value: `-sysf FILE` is `-s ysf`, a session. Boolean short flags may
    cluster (`-qn`); a word with a value-taking letter in it is refused."""
    known = own._option_string_actions
    for token in argv:
        if token == "--":
            break
        name = token.partition("=")[0]
        if (not token.startswith("-") or token.startswith("--") or len(token) < 2
                or " " in token or name in known or _NEGATIVE_NUMBER.fullmatch(token)):
            continue
        letters = [known.get("-" + letter) for letter in name[1:]]
        if letters and all(action is not None and action.nargs == 0 for action in letters):
            continue
        own.error(msgs.UNKNOWN_OPTION.text(option=token))


@dataclass(frozen=True)
class Arg:
    """One argument of a js command line: an option with the value it takes,
    or a positional word."""

    words: tuple[str, ...]
    # The option string it names; None for a positional word.
    option: str | None = None
    # The parser destination the option sets; None for a positional word or
    # an option the parser does not define.
    dest: str | None = None
    # The value the option takes, or the positional word; None for an option
    # that takes none.
    value: str | None = None
    # How a value inside the option's own word is joined to it: "=" for
    # `--flag=value`, "" for `-xVALUE`; None when the value is a word of its
    # own or there is none.
    sep: str | None = None

    def given(self, value: str) -> tuple[str, ...]:
        """This option taking `value`, written the way this argument is. A
        value the parser would read as an option when it is a word of its own
        is joined to the option with `=`."""
        if self.sep is not None:
            return (f"{self.option}{self.sep}{value}",)
        if _option(parser(), value) is not None:
            return (f"{self.option}={value}",)
        return (self.option, value)


def read(argv: list[str]) -> list[Arg]:
    """`argv` as the js parser reads it. Every word from `--` on is a
    positional. A cluster of switches (`-qn`) is one Arg named by its first."""
    js = parser()
    args: list[Arg] = []
    index = 0
    while index < len(argv):
        word = argv[index]
        if word == "--":
            args += [Arg((rest,), value=rest) for rest in argv[index:]]
            break
        found = _option(js, word)
        if found is None:
            args.append(Arg((word,), value=word))
            index += 1
            continue
        action, option, sep, inline = found
        if action is None:
            args.append(Arg((word,), option))
            index += 1
            continue
        if action.nargs not in (None, "?", "*", 0):
            raise ValueError(f"{option} takes nargs={action.nargs!r}, which read() does not know")
        if action.nargs == "*" and sep is None:
            end = index + 1
            while end < len(argv) and argv[end] != "--" and _option(js, argv[end]) is None:
                end += 1
            values = argv[index + 1:end]
            args.append(Arg((word, *values), option, action.dest, " ".join(values) if values else None))
            index = end
        elif action.nargs == 0:
            args.append(Arg((word,), option, action.dest))
            index += 1
        elif sep is not None:
            args.append(Arg((word,), option, action.dest, inline, sep))
            index += 1
        elif index + 1 < len(argv) and argv[index + 1] != "--" and _option(js, argv[index + 1]) is None:
            args.append(Arg((word, argv[index + 1]), option, action.dest, argv[index + 1]))
            index += 2
        else:
            args.append(Arg((word,), option, action.dest))
            index += 1
    return args


def _option(js: argparse.ArgumentParser, word: str) -> tuple[argparse.Action | None, str, str | None, str | None] | None:
    """(action, option string, sep, inline value) for a word argparse reads as
    an option, the action None when the parser has no such option; None for
    a word it reads as a value. The parser has allow_abbrev off."""
    actions = js._option_string_actions
    if not word.startswith("-"):
        return None
    if word in actions:
        return actions[word], word, None, None
    if PIECE.fullmatch(word):
        return actions[word[:2]], word, None, None
    if len(word) == 1:
        return None
    head, sep, tail = word.partition("=")
    if sep and head in actions:
        return actions[head], head, sep, tail
    if word[1] != "-" and word[:2] in actions:
        return actions[word[:2]], word[:2], "", word[2:]
    if js._negative_number_matcher.match(word) and not js._has_negative_number_optionals:
        return None
    if " " in word:
        return None
    return None, word, None, None


def words(args: list[Arg]) -> list[str]:
    """The argv `args` were read from, or are rewritten into."""
    return [word for arg in args for word in arg.words]


def argv(*given: tuple[str, Any]) -> list[str]:
    """The words that give each (option, value) pair: nothing for None or
    False, the option alone for a switch, the option before each item for a
    repeated option, else the option and the value."""
    actions = parser()._option_string_actions
    out: list[str] = []
    for option, value in given:
        action = actions[option]
        if value is None or value is False:
            continue
        if action.nargs == 0:
            out.append(option)
        elif isinstance(action, argparse._AppendAction):
            for item in value:
                out += [option, item]
        else:
            out += [option, str(value)]
    return out


def flag(dest: str) -> str:
    """The option that sets parser destination `dest`: its long form when it
    has one."""
    for action in parser()._actions:
        if action.dest == dest and action.option_strings:
            return action.option_strings[-1]
    raise KeyError(dest)


def options_argv(options: Any) -> list[str]:
    """The options that give a run `options` (a `cli_options.RunOptions`),
    each field through the parser option of the same name, in field order.
    The agent is not among them: the command names the agent it resolved."""
    return argv(*((flag(field.name), getattr(options, field.name))
                  for field in fields(options) if field.name != "agent"))


# This process's js command line as `cli` dispatched it, --home taken out
# (`cli._setup`).
INVOKED: list[str] = []

# The parser destinations of a run's options: how it runs, not which chat,
# agent, directory, prompt or mode it starts. A js started again in a new chat
# of the same run (`/agent NAME` in window 1, `/new`) is given them again.
RUN_OPTION_DESTS = frozenset({
    "model", "url", "reasoning", "max_out", "template_kwargs", *sampling_mod.SAMPLING_FIELDS,
    "system_prompt_file", "system_prompt", "you_are", "append_system_prompt", "no_env", "chat", "tools",
    "no_tools", "pi", "pi_strict", "no_agents_md", "no_skills", "no_mcp", "debug", "debug_file", "quiet",
    "extras", "presets", "no_local_config", "no_global_config", "im_a_pussy", "no_shell_history",
})


def run_option_words(argv: list[str]) -> list[str]:
    """The words of ``argv`` that give a run's options (`RUN_OPTION_DESTS`),
    as they were written and in their order. --bare is the slim agent and the
    options besides the agent it stands for: those it gives as they are."""
    out: list[str] = []
    for arg in read(argv):
        if arg.dest == "bare":
            out += ["--no-env", "--no-skills", "--no-mcp"]
        elif arg.dest in RUN_OPTION_DESTS:
            out += arg.words
    return out


def isolate_argv() -> tuple[tuple[str, bool], ...]:
    """The (option, value) pairs that repeat this run's --isolate or
    --no-isolate, for `argv`."""
    override = paths.isolate_override()
    return (("--isolate", override is True), ("--no-isolate", override is False))
