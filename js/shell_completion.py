"""`js completions bash|zsh|fish`: the script that completes a `js` command
line at Tab, printed. `install.sh` writes all three on every install.

Nothing here lists an option. `commands()` walks the argparse parser of js and
of every js command (`js.commands.COMMANDS`) and takes each option's strings,
what follows it and its help from there, so a new one is in the scripts the
next time they are written. What an option's value is comes from, in order:
its argparse `choices`; its long name, for the few whose values js keeps
(`VALUES`); its metavar or type, for a file or a directory. Any other value
completes nothing.

A script holds what does not change between installs: commands, options,
choices, provider ids, setting keys, effort words. For the rest (agents,
models, logins, sessions, presets) it runs `js.complete_values` with the
installed release's Python.

Each script is the same walk in its shell's words. It reads the line up to the
cursor, moving to a command's own table when a word names one, then offers what
fits there. A place that takes a value is `COUNT SOURCE...`: COUNT is `1` for a
value that must follow, `?` for one that may, `*` for any number; a SOURCE is
`files`, `dirs`, `+KIND` for `js.complete_values` or `%LIST` for a list in the
script."""

from __future__ import annotations

import argparse
import importlib
import os
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import commands as js_commands, messages as msgs

SHELLS = ("bash", "zsh", "fish")
MARKER = "written by `js completions"

# The options whose values js keeps, by their long name on any command.
VALUES = {
    "--agent": ("+agents",),
    "--verify": ("+agents",),
    "--model": ("+models",),
    "--session": ("+sessions",),
    "--compact": ("+sessions",),
    "--preset": ("+presets",),
    "--extra": ("%settings",),
    "--reasoning": ("%effort",),
    "--provider": ("%login-providers",),
}
# The same for a word with no option before it: (command, its dest).
WORDS = {
    ("js auth login", "target"): ("+logins", "%providers"),
    ("js auth logout", "name"): ("+logins",),
    ("js auth models", "target"): ("+logins",),
}
# js options that hand the rest of the line to a command (`js.cli._auth_short_name`).
SHORT_NAMES = {"--login": "js auth login", "--logout": "js auth logout", "--models-edit": "js auth models"}
_METAVARS = {"PATH": ("files",), "FILE": ("files",), "DIR": ("dirs",)}
_ABOUT_MAX = 76


@dataclass
class Command:
    """One command line js parses: `js`, `js auth`, `js auth login`, ..."""
    name: str
    about: str = ""
    # Each option string and its help.
    options: dict[str, str] = field(default_factory=dict)
    # What follows an option, and what each word without one is: its number,
    # or `rest` for any number of them.
    values: dict[str, str] = field(default_factory=dict)
    words: dict[str, str] = field(default_factory=dict)
    # The commands its first word may name, and their help.
    commands: dict[str, str] = field(default_factory=dict)


def _about(text: str) -> str:
    """The first sentence of a help text, on one short line. A command's
    description starts with a line of its own."""
    first = text.strip().partition("\n")[0]
    text = re.split(r"(?<!e\.g)(?<!i\.e)[.;] ", first, maxsplit=1)[0].rstrip(".:")
    if text.count("(") > text.count(")"):
        text = text.rpartition(" (")[0]
    if len(text) <= _ABOUT_MAX:
        return text
    whole = text[:_ABOUT_MAX].rpartition(": ")[0]
    if len(whole) > _ABOUT_MAX // 3:
        return whole
    return text[:_ABOUT_MAX].rsplit(" ", 1)[0].rstrip(",") + "…"


def _parsers() -> list[tuple[str, str, argparse.ArgumentParser]]:
    """Every command: its name, its help and its parser, js first."""
    from . import auth_cli, command_line, init_cli

    found = [("js", "", command_line.parser())]
    for name, command in js_commands.COMMANDS.items():
        if command.in_shell:
            made = (auth_cli.auth_parser() if name == "auth"
                    else importlib.import_module(f"{__package__}.{command.shell}").parser())
            found.append((f"js {name}", command.doc.words(), made[0] if isinstance(made, tuple) else made))
    auth = {"login": auth_cli.login_parser, "logout": auth_cli.logout_parser, "list": auth_cli.list_parser,
            "models": lambda: auth_cli.login_parser("js auth models", models=True)}
    named = next(action.choices for action in auth_cli.auth_parser()._actions if action.dest == "command")
    subcommands = [*((f"js auth {name}", auth[name]()) for name in named), ("js init agent", init_cli.agent_parser())]
    return found + [(name, parser.description or "", parser) for name, parser in subcommands]


def _value(command: str, action: argparse.Action, lists: dict[str, tuple[str, ...]]) -> str:
    """What completes ``action``'s value, `COUNT SOURCE...`."""
    count = {None: "1", "?": "?", "*": "*", "+": "*"}[action.nargs]
    if action.choices is not None:
        name = "-".join([*command.split()[1:], action.dest])
        lists[name] = tuple(str(choice) for choice in action.choices)
        sources: tuple[str, ...] = ("%" + name,)
    elif action.option_strings:
        sources = next((VALUES[option] for option in action.option_strings if option in VALUES), ())
    else:
        sources = WORDS.get((command, action.dest), ())
    if not sources:
        sources = _METAVARS.get(str(action.metavar), ("files",) if action.type is Path else ())
    return " ".join((count, *sources))


def commands() -> tuple[dict[str, Command], dict[str, tuple[str, ...]]]:
    """Every command js parses by its name, and the lists its values name."""
    from . import logins, providers, setting_choices, settings

    known = sorted({provider.id for provider in providers.login_providers()})
    lists = {
        "providers": tuple(known),
        # --provider refuses the shapes, which --api takes.
        "login-providers": tuple(name for name in known if name not in logins.API_SHAPES),
        "settings": tuple(f"{spec.key}=" for spec in settings.REGISTRY),
        "effort": setting_choices.for_setting("EFFORT").values,
    }
    found: dict[str, Command] = {}
    for name, about, parser in _parsers():
        command = found[name] = Command(name, _about(about))
        above, _, word = name.rpartition(" ")
        if above:
            found[above].commands[word] = command.about
        # js.home_cli takes --home out of any line before its command reads it.
        command.values["--home"] = "1 dirs"
        # The words after `js auth COMMAND` are that command's own.
        words = [] if name == "js auth" else [action for action in parser._actions if not action.option_strings]
        for at, action in enumerate(words):
            count, _, sources = _value(name, action, lists).partition(" ")
            if sources:
                command.words["rest" if count == "*" else str(at)] = f"{count} {sources}"
        for action in parser._actions:
            if not action.option_strings:
                continue
            about = _about(parser._get_formatter()._expand_help(action)) if action.help else ""
            for option in action.option_strings:
                command.options[option] = about
                if action.nargs != 0:
                    command.values[option] = _value(name, action, lists)
    for option in SHORT_NAMES:
        # The word after it is the first of the command it stands for.
        del found["js"].values[option]
    return found, lists


def helper_python() -> str:
    """The Python of the installed release, found as the `js` launcher finds it
    (`just release`): under `current`, so it stays right when a release is
    replaced. This Python where no release is installed."""
    root = os.environ.get("JS_RELEASE_ROOT") or str(Path.home() / ".local" / "share" / "js")
    installed = Path(os.path.abspath(root)) / "current" / ".venv" / "bin" / "python"
    return str(installed) if installed.exists() else sys.executable


def _head(shell: str) -> str:
    return (f"# Tab completion of js for {shell}, {MARKER} {shell}`.\n"
            "# `just install` writes it again from js's own parsers; edits here are lost.\n")


def _table(rows: dict[str, str], quote: Callable[[str], str]) -> str:
    """The rows of an associative array in bash."""
    return "\n".join(f"        [{quote(key)}]={quote(value)}" for key, value in rows.items())


def _tables(found: dict[str, Command]) -> tuple[dict[str, str], dict[str, str]]:
    """What follows each `COMMAND OPTION`, and is each `COMMAND NUMBER`."""
    return ({f"{name} {option}": value for name, command in found.items() for option, value in command.values.items()},
            {f"{name} {at}": value for name, command in found.items() for at, value in command.words.items()})


BASH = r'''
_js_complete() {
    local -A values=(
@VALUES@
    )
    local -A places=(
@PLACES@
    )
    local -A subcommands=(
@SUBCOMMANDS@
    )
    local -A options=(
@OPTIONS@
    )
    local -A lists=(
@LISTS@
    )
    local -A short_names=(
@SHORT_NAMES@
    )
    COMPREPLY=()

    # The line's words up to the cursor. bash also splits them at = and :
    # (COMP_WORDBREAKS); what no space separates is one word again.
    local line=$COMP_LINE i word rest
    local -a typed=()
    if [[ -n $line ]]; then line=${line:0:COMP_POINT}; else line="${COMP_WORDS[*]:0:COMP_CWORD+1}"; fi
    for ((i = 0; i <= COMP_CWORD; i++)); do
        word=${COMP_WORDS[i]} rest=${line#"${line%%[![:space:]]*}"}
        if ((i == 0)) || [[ $rest != "$line" ]]; then typed+=(""); fi
        if ((i == COMP_CWORD)); then word=$rest; fi
        typed[-1]+=$word line=${rest#"$word"}
    done

    local at=js place=0 first=1 option= count= ended= home= dir= flag=
    for word in "${typed[@]:1:${#typed[@]}-2}"; do
        if [[ $word == *[\'\"\\]* ]]; then word=${word//[\'\"\\]/}; fi
        if [[ -n $option ]]; then
            if [[ $count == 1 || $word == - || $word != -* ]]; then
                case $option in --home) home=$word ;; -C) dir=$word ;; esac
                if [[ $count != '*' ]]; then option=; fi
                continue
            fi
            option=
        fi
        if [[ -n $ended || $word != -?* ]]; then
            if [[ -n $first && -z $ended && " ${subcommands[$at]} " == *" $word "* ]]; then
                at+=" $word"
            else
                place=$((place + 1)) first=
            fi
        elif [[ $word == -- ]]; then
            ended=1
        else
            flag=${word%%=*}
            if [[ $at == js && $flag =~ ^-[pf][0-9]+$ ]]; then flag=${flag:0:2}; fi
            if [[ $flag != --home ]]; then first=; fi
            if [[ $at == js && -n ${short_names[$flag]} ]]; then
                at=${short_names[$flag]} place=0
                if [[ $word == *=* ]]; then place=1; fi
            elif [[ $word == --home=* ]]; then
                home=${word#*=}
            elif [[ $word == -C?* ]]; then
                dir=${word#-C} dir=${dir#=}
            elif [[ $word != *=* && -n ${values["$at $flag"]} ]]; then
                option=$flag count=${values["$at $flag"]%% *}
            fi
        fi
    done

    # What fits under the cursor: LEAD is what stays in front of the value.
    local whole=${typed[-1]} cur=${typed[-1]} lead= offer= names= quoted=
    if [[ -n $option && ( $count == 1 || $cur != -* ) ]]; then
        offer=${values["$at $option"]#"$count"}
    elif [[ -z $ended && $cur == --*=* ]]; then
        flag=${cur%%=*} lead=$flag= cur=${cur#*=}
        if [[ $at == js && -n ${short_names[$flag]} ]]; then
            offer=${places["${short_names[$flag]} 0"]#* }
        else
            offer=${values["$at $flag"]#* }
        fi
    elif [[ -z $ended && $cur == -* ]]; then
        names=${options[$at]}
    else
        offer=${places["$at $place"]:-${places["$at rest"]}} offer=${offer#* }
        if [[ -n $first && -z $ended ]]; then names=${subcommands[$at]}; fi
        if [[ -z $cur && -z $offer && -z $ended ]]; then names+=" ${options[$at]}"; fi
    fi
    case $cur in [\'\"]*) quoted=1 cur=${cur:1} ;; *) cur=${cur//\\/} ;; esac

    local source name
    local -a sources=() found=() some=()
    read -ra sources <<<"$offer"
    read -ra some <<<"$names"
    for name in "${some[@]}"; do
        if [[ $name == "$cur"* ]]; then found+=("$name"); fi
    done
    for source in "${sources[@]}"; do
        some=()
        case $source in
            files) compopt -o filenames 2>/dev/null; mapfile -t some < <(compgen -f -- "$cur") ;;
            dirs) compopt -o filenames 2>/dev/null; mapfile -t some < <(compgen -d -- "$cur") ;;
            %*) if [[ $source == %settings ]]; then compopt -o nospace 2>/dev/null; fi
                read -ra some <<<"${lists[${source#%}]}" ;;
            +*) mapfile -t some < <(@PYTHON@ -I -m js.complete_values ${home:+--home "$home"} \
                    ${dir:+-C "$dir"} "${source#+}" "$cur" 2>/dev/null)
                if [[ -z $quoted ]]; then
                    for i in "${!some[@]}"; do
                        if [[ ${some[i]} == *[^[:alnum:]_./:@%+=,-]* ]]; then printf -v "some[i]" %q "${some[i]}"; fi
                    done
                fi ;;
        esac
        for name in "${some[@]}"; do
            if [[ $source != %* || $name == "$cur"* ]]; then found+=("$name"); fi
        done
    done

    # bash replaces only what follows the last of its word breaks.
    local breaks=${COMP_WORDBREAKS//[[:space:]\'\"]/} kept=
    if [[ -z $quoted && -n $breaks ]]; then
        kept=$whole
        while [[ -n $kept && $breaks != *"${kept: -1}"* ]]; do kept=${kept%?}; done
    fi
    for name in "${found[@]}"; do
        name=$lead$name
        COMPREPLY+=("${name#"$kept"}")
    done
}
complete -F _js_complete js
'''


def bash(found: dict[str, Command], lists: dict[str, tuple[str, ...]], python: str) -> str:
    values, places = _tables(found)
    rows = {
        "VALUES": values, "PLACES": places, "SHORT_NAMES": SHORT_NAMES,
        "SUBCOMMANDS": {name: " ".join(command.commands) for name, command in found.items() if command.commands},
        "OPTIONS": {name: " ".join(command.options) for name, command in found.items()},
        "LISTS": {name: " ".join(words) for name, words in lists.items()},
    }
    return _head("bash") + _fill(BASH, {name: _table(row, shlex.quote) for name, row in rows.items()}
                                 | {"PYTHON": shlex.quote(python)})


ZSH = r'''
_js() {
    local -A values places lists short_names
    values=(
@VALUES@
    )
    places=(
@PLACES@
    )
    lists=(
@LISTS@
    )
    short_names=(
@SHORT_NAMES@
    )

    local at=js option= count= ended= home= dir= flag= word=
    local -i place=0 first=1
    local -a subcommands options
    _js_names
    for word in "${(@Q)words[2,CURRENT-1]}"; do
        if [[ -n $option ]]; then
            if [[ $count == 1 || $word == - || $word != -* ]]; then
                case $option in (--home) home=$word ;; (-C) dir=$word ;; esac
                [[ $count == '*' ]] || option=
                continue
            fi
            option=
        fi
        if [[ -n $ended || $word != -?* ]]; then
            if (( first )) && [[ -z $ended ]] && (( ${subcommands[(I)$word(|:*)]} )); then
                at+=" $word"
                _js_names
            else
                place+=1 first=0
            fi
        elif [[ $word == -- ]]; then
            ended=1
        else
            flag=${word%%=*}
            [[ $at == js && $flag == -[pf]<-> ]] && flag=${flag[1,2]}
            [[ $flag == --home ]] || first=0
            if [[ $at == js && -n ${short_names[$flag]} ]]; then
                at=${short_names[$flag]} place=0
                [[ $word == *=* ]] && place=1
                _js_names
            elif [[ $word == --home=* ]]; then
                home=${word#*=}
            elif [[ $word == -C?* ]]; then
                dir=${${word#-C}#=}
            elif [[ $word != *=* && -n ${values[$at $flag]} ]]; then
                option=$flag count=${values[$at $flag]%% *}
            fi
        fi
    done

    # What fits under the cursor.
    local offer= expl source kind
    local -i ret=1
    if [[ -n $option && ( $count == 1 || $PREFIX != -* ) ]]; then
        offer=${values[$at $option]#* }
        [[ $offer == $count ]] && offer=
    elif [[ -z $ended && $PREFIX == --*=* ]]; then
        flag=${PREFIX%%=*}
        compset -P "$flag="
        if [[ $at == js && -n ${short_names[$flag]} ]]; then
            offer=${places[${short_names[$flag]} 0]#* }
        else
            offer=${values[$at $flag]#* }
        fi
    elif [[ -z $ended && $PREFIX == -* ]]; then
        _describe -O 'option' options && ret=0
    else
        offer=${places[$at $place]:-${places[$at rest]}}
        offer=${offer#* }
        if (( first && $#subcommands )) && [[ -z $ended ]]; then
            _describe -t commands 'command' subcommands && ret=0
        fi
        if [[ -z $PREFIX && -z $offer && -z $ended ]]; then
            _describe -O 'option' options && ret=0
        fi
    fi

    local -a some
    for source in ${=offer}; do
        kind=${source#[+%]}
        case $source in
            (files) _files && ret=0 ;;
            (dirs) _files -/ && ret=0 ;;
            (%settings) some=( ${=lists[settings]} )
                _wanted settings expl 'setting' compadd -S '' -a some && ret=0 ;;
            (%*) some=( ${=lists[$kind]} )
                _wanted $kind expl "${kind//-/ }" compadd -a some && ret=0 ;;
            # Up to the last comma, which a list of presets has; zsh matches the rest.
            (+*) some=( ${(f)"$(@PYTHON@ -I -m js.complete_values ${home:+--home} ${home:+"$home"} \
                    ${dir:+-C} ${dir:+"$dir"} $kind "${(M)${(Q)PREFIX}##*,}" 2>/dev/null)"} )
                _wanted $kind expl "$kind" compadd -a some && ret=0 ;;
        esac
    done
    return ret
}

# The commands and options of $at, as NAME:HELP.
_js_names() {
    subcommands=() options=()
    case $at in
@NAMES@
    esac
}

if [[ $funcstack[1] == _js ]]; then
    _js "$@"
else
    compdef _js js
fi
'''


def zsh(found: dict[str, Command], lists: dict[str, tuple[str, ...]], python: str) -> str:
    def rows(table: dict[str, str]) -> str:
        return "\n".join(f"        {shlex.quote(key)} {shlex.quote(value)}" for key, value in table.items())

    def described(names: dict[str, str]) -> str:
        # _describe reads a backslash as quoting the character after it.
        return "\n".join("                " + shlex.quote(name + (":" + about.replace("\\", "\\\\") if about else ""))
                         for name, about in names.items())

    values, places = _tables(found)
    names = "\n".join(
        f"        ({shlex.quote(name)})\n"
        + (f"            subcommands=(\n{described(command.commands)}\n            )\n" if command.commands else "")
        + f"            options=(\n{described(command.options)}\n            ) ;;"
        for name, command in found.items())
    return "#compdef js\n" + _head("zsh") + _fill(ZSH, {
        "VALUES": rows(values), "PLACES": rows(places), "SHORT_NAMES": rows(SHORT_NAMES),
        "LISTS": rows({name: " ".join(words) for name, words in lists.items()}),
        "NAMES": names, "PYTHON": shlex.quote(python)})


FISH = r'''
# What follows an option (`js auth login --api`) and what the word at a place
# is (`js auth login 0`).
function __js_value
    switch $argv[1]
@VALUES@
    end
end

function __js_list
    switch $argv[1]
@LISTS@
    end
end

function __js_subcommands
    switch $argv[1]
@SUBCOMMANDS@
    end
end

function __js_options
    switch $argv[1]
@OPTIONS@
    end
end

function __js_short_name
    switch $argv[1]
@SHORT_NAMES@
    end
end

function __js_complete
    set -l typed (commandline -xpc 2>/dev/null; or commandline -opc)
    set -l cur (commandline -ct)
    set -l at js
    set -l place 0
    set -l first 1
    set -l option
    set -l count
    set -l ended
    set -l where
    for word in $typed[2..]
        if set -q option[1]
            if test "$count" = 1 -o "$word" = -; or not string match -q -- '-*' $word
                switch $option
                    case --home
                        set -a where --home $word
                    case -C
                        set -a where -C $word
                end
                test "$count" = '*'; or set option
                continue
            end
            set option
        end
        if set -q ended[1]; or not string match -qr -- '^-.' $word
            if set -q first[1]; and not set -q ended[1]; and contains -- $word (__js_subcommands $at | string split -f 1 \t)
                set at "$at $word"
            else
                set place (math $place + 1)
                set first
            end
        else if test "$word" = --
            set ended 1
        else
            set -l flag (string split -m 1 = -- $word)[1]
            test "$at" = js; and set flag (string replace -r -- '^(-[pf])[0-9]+$' '$1' $flag)
            test "$flag" = --home; or set first
            set -l short
            test "$at" = js; and set short (__js_short_name $flag)
            set -l value (string split ' ' -- (__js_value "$at $flag"))
            if set -q short[1]
                set at $short
                set place 0
                string match -q -- '*=*' $word; and set place 1
            else if string match -q -- '--home=*' $word
                set -a where --home (string replace -- --home= '' $word)
            else if string match -qr -- '^-C.' $word
                set -a where -C (string replace -r -- '^-C=?' '' $word)
            else if set -q value[1]; and not string match -q -- '*=*' $word
                set option $flag
                set count $value[1]
            end
        end
    end

    # What fits under the cursor: LEAD is what stays in front of the value.
    set -l lead
    set -l offer
    if set -q option[1]; and begin
            test "$count" = 1; or not string match -q -- '-*' $cur
        end
        set offer (string split ' ' -- (__js_value "$at $option"))
    else if not set -q ended[1]; and string match -q -- '--*=*' $cur
        set -l parts (string split -m 1 = -- $cur)
        set lead $parts[1]=
        set cur $parts[2]
        set -l short
        test "$at" = js; and set short (__js_short_name $parts[1])
        if set -q short[1]
            set offer (string split ' ' -- (__js_value "$short 0"))
        else
            set offer (string split ' ' -- (__js_value "$at $parts[1]"))
        end
    else if not set -q ended[1]; and string match -q -- '-*' $cur
        __js_options $at
    else
        set offer (string split ' ' -- (__js_value "$at $place"; or __js_value "$at rest"))
        if not set -q ended[1]
            set -q first[1]; and __js_subcommands $at
            test -z "$cur"; and not set -q offer[2]; and __js_options $at
        end
    end
    for source in $offer[2..]
        switch $source
            case files
                __fish_complete_path $cur
            case dirs
                __fish_complete_directories $cur ''
            case '%*'
                __js_list (string sub -s 2 -- $source)
            case '+*'
                # Up to the last comma, which a list of presets has; fish matches the rest.
                @PYTHON@ -I -m js.complete_values $where (string sub -s 2 -- $source) \
                    (string replace -r -- '[^,]*$' '' $cur) 2>/dev/null
        end
    end | string replace -r -- '^' "$lead"
end

complete -c js -f -a '(__js_complete)'
'''


def _fish_quote(text: str) -> str:
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def fish(found: dict[str, Command], lists: dict[str, tuple[str, ...]], python: str) -> str:
    def printed(words: dict[str, str] | tuple[str, ...]) -> str:
        """One candidate a line, its help after a tab."""
        rows = words if isinstance(words, dict) else dict.fromkeys(words, "")
        return "\n".join(f"            printf '%s\\n' {_fish_quote(word)}" + (f"\\t{_fish_quote(about)}" if about else "")
                         for word, about in rows.items())

    def cases(rows: dict[str, dict[str, str] | tuple[str, ...]]) -> str:
        return "\n".join(f"        case {_fish_quote(key)}\n{printed(row)}" for key, row in rows.items())

    values, places = _tables(found)
    # The options whose value is of one kind are one case.
    same: dict[str, list[str]] = {}
    for key, value in (values | places).items():
        same.setdefault(value, []).append(key)
    return _head("fish") + _fill(FISH, {
        "VALUES": "\n".join(f"        case {' '.join(map(_fish_quote, keys))}\n            echo {_fish_quote(value)}"
                            for value, keys in same.items()) + "\n        case '*'\n            return 1",
        "LISTS": cases(dict(lists)),
        "SUBCOMMANDS": cases({name: command.commands for name, command in found.items() if command.commands}),
        "OPTIONS": cases({name: command.options for name, command in found.items()}),
        "SHORT_NAMES": cases({option: (name,) for option, name in SHORT_NAMES.items()}),
        "PYTHON": _fish_quote(python)})


def _fill(template: str, holes: dict[str, str]) -> str:
    return re.sub(r"@([A-Z_]+)@", lambda hole: holes[hole[1]], template)


def script(shell: str) -> str:
    """The completion script of ``shell``."""
    found, lists = commands()
    return {"bash": bash, "zsh": zsh, "fish": fish}[shell](found, lists, helper_python())


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js completions", allow_abbrev=False,
                            description=msgs.COMPLETIONS_DESCRIPTION.words())
    p.add_argument("shell", metavar="SHELL", choices=SHELLS, help=msgs.COMPLETIONS_OPT_SHELL.words())
    return p


def main(argv: list[str]) -> int:
    sys.stdout.write(script(parser().parse_args(argv).shell))
    return 0
