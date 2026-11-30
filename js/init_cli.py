"""`js init`, `js init --full` and `js init agent NAME`: scaffolding.

Run in the js home, in the directory holding it as `.js`, or with --home
naming it, `js init` makes the home's directories and an empty jsrc
(`js.init_home`), with `-b` starting over and `-a` starting over with a
tarball of the old home. Anywhere else it makes the
current directory a js project: a git repository when it
is not inside one, and a `.js/` laid out like the home for the parts a project
has: an empty `jsrc`, the `etc/agents/`, `etc/commands/`, `lib/skills/` and
`bin/` directories, each kept in git by a `.gitkeep`, and the links
`agents -> etc/agents` and `skills -> lib/skills`. `--full` adds a README.md, a LICENSE and a .gitignore.
`js init agent NAME` creates an agent with an agent.yaml and an empty
01-prompt.md. Flags set manifest keys and `-p` sets the prompt. `-j` takes
the agent definition as one JSON object.

Nothing that exists is written to: a file is created with exclusive mode and
a directory with a plain mkdir, so a path that is already there (a dangling
symlink included) is left as it is and reported as left alone. The texts
written come from `defaults/scaffold/`, found through the setup layers, so a
home `etc/scaffold/` file replaces the stock one. agent.yaml, README.md and
LICENSE have `${...}` holes. gitignore is copied as it is.
"""

from __future__ import annotations

import argparse
import datetime
import getpass
import json
import subprocess
from pathlib import Path
from string import Template

import yaml

from . import agent_files, init_home, messages as msgs, paths, persona

# The directories of a project `.js/`, beside its jsrc.
PROJECT_DIRS = tuple(str(rel) for rel in (paths.AGENTS_REL, paths.COMMANDS_REL, paths.SKILLS_REL, paths.BIN_REL))
_KEEP = ".gitkeep"


def parser() -> argparse.ArgumentParser:
    """`js init [--full | -b | -a [DIR]]`."""
    p = msgs.ArgumentParser(prog="js init", allow_abbrev=False, description=msgs.INIT_DESCRIPTION.words(),
                            epilog=msgs.INIT_EPILOG.words())
    p.add_argument("--full", action="store_true", help=msgs.INIT_OPT_FULL.words())
    home = p.add_mutually_exclusive_group()
    home.add_argument("-b", "--backup", action="store_true", help=msgs.INIT_OPT_BACKUP.words())
    home.add_argument("-a", "--archive", nargs="?", const="", metavar="DIR", help=msgs.INIT_OPT_ARCHIVE.words())
    return p


def agent_parser() -> argparse.ArgumentParser:
    """`js init agent [-t TOOLS] [-m MODEL] ... [-p PROMPT] NAME`, or `js init agent -j JSON`."""
    p = msgs.ArgumentParser(prog="js init agent", allow_abbrev=False,
                            description=msgs.INIT_AGENT_DESCRIPTION.words(),
                            epilog=msgs.INIT_AGENT_EPILOG.words())
    p.add_argument("name", metavar="NAME", nargs="?", help=msgs.INIT_OPT_AGENT_NAME.words())
    p.add_argument("-t", "--tools", metavar="LIST", help=msgs.INIT_OPT_AGENT_TOOLS.words())
    p.add_argument("-m", "--model", help=msgs.INIT_OPT_AGENT_MODEL.words())
    p.add_argument("--secondary-model", metavar="MODEL", help=msgs.INIT_OPT_AGENT_SECONDARY_MODEL.words())
    p.add_argument("-r", "--reasoning", metavar="EFFORT", help=msgs.INIT_OPT_AGENT_REASONING.words())
    p.add_argument("--max-tokens", metavar="N", type=int, help=msgs.INIT_OPT_AGENT_MAX_TOKENS.words())
    p.add_argument("-p", "--prompt", help=msgs.INIT_OPT_AGENT_PROMPT.words())
    p.add_argument("-j", "--json", metavar="JSON", help=msgs.INIT_OPT_AGENT_JSON.words())
    p.add_argument("--kind", choices=agent_files.AGENT_KINDS, help=msgs.INIT_OPT_AGENT_KIND.words())
    p.add_argument("--description", metavar="TEXT", help=msgs.INIT_OPT_AGENT_DESCRIPTION.words())
    return p


# `js init agent` flags that set an agent.yaml key, by argparse dest and key.
_MANIFEST_FLAGS = (("tools", "tools"), ("model", "model"), ("secondary_model", "secondary_model"),
                   ("reasoning", "reasoning"), ("max_tokens", "max_tokens"))


def _split_list(text: str) -> list[str]:
    """`a:eager,b:eager` as its entries, blanks dropped."""
    return [item.strip() for item in text.split(",") if item.strip()]


def _tools_list(text: str) -> list[str]:
    """`-t shell,kernel,patch:lazy` as agent.yaml entries: an entry without
    a modifier, a name or a glob, is `:eager`; one with a colon is as typed."""
    return [item if ":" in item else item + ":eager" for item in _split_list(text)]


def _tools_value(raw):
    """A JSON `tools` value as agent.yaml entries: a mapping of tool to
    modifier (`{"shell": "eager"}`), or a list as it is. Every entry names
    its modifier, as in agent.yaml."""
    if isinstance(raw, dict):
        return [f"{tool}:{modifier}" for tool, modifier in raw.items()]
    return raw


def agent_order(args: argparse.Namespace, p: argparse.ArgumentParser) -> tuple[str, dict, str]:
    """The agent name, the agent.yaml keys to set and the prompt text a
    `js init agent` command line asks for. `-j` carries the whole order: the
    agent under `agent` (or NAME), the prompt under `prompt`, and agent.yaml
    keys as they are; no other flag goes with it."""
    if args.json is None:
        if args.name is None:
            p.error(msgs.INIT_AGENT_NAME_MISSING.text())
        keys = {key: getattr(args, dest) for dest, key in _MANIFEST_FLAGS if getattr(args, dest) is not None}
        if "tools" in keys:
            keys["tools"] = _tools_list(keys["tools"])
        return args.name, keys, args.prompt or ""
    others = [flag for flag, dest in (("-p", "prompt"), ("--kind", "kind"), ("--description", "description"), *(("--" + d.replace("_", "-"), d) for d, _ in _MANIFEST_FLAGS))
              if getattr(args, dest) is not None]
    if others:
        p.error(msgs.INIT_AGENT_JSON_ALONE.text(flags=", ".join(others)))
    try:
        order = json.loads(args.json)
    except json.JSONDecodeError as exc:
        p.error(msgs.INIT_AGENT_JSON_INVALID.text(error=exc))
    if not isinstance(order, dict):
        p.error(msgs.INIT_AGENT_JSON_NOT_OBJECT.text())
    keys = dict(order)
    name = keys.pop("agent", None)
    if name is None:
        name = args.name
    elif args.name is not None and args.name != name:
        p.error(msgs.INIT_AGENT_JSON_NAME_DIFFERS.text(name=args.name, agent=name))
    if not isinstance(name, str) or not name:
        p.error(msgs.INIT_AGENT_NAME_MISSING.text())
    prompt = keys.pop("prompt", "")
    if not isinstance(prompt, str):
        p.error(msgs.INIT_AGENT_JSON_PROMPT_NOT_TEXT.text())
    if "tools" in keys:
        keys["tools"] = _tools_value(keys["tools"])
    return name, keys, prompt


def main(argv: list[str]) -> int:
    """`js init [--full]`, or `js init agent ...` when the first word is `agent`."""
    if argv[:1] == ["agent"]:
        p = agent_parser()
        args = p.parse_args(argv[1:])
        name, keys, prompt = agent_order(args, p)
        return run_init_agent(name, manifest=keys, prompt=prompt, kind=args.kind, description=args.description)
    p = parser()
    args = p.parse_args(argv)
    if in_home(Path.cwd()):
        if args.full:
            p.error(msgs.INIT_FULL_IN_HOME.text())
        archive = None if args.archive is None else (
            Path(args.archive).expanduser() if args.archive else paths.home().parent)
        return init_home.run(paths.home(), backup=args.backup, archive=archive)
    for flag in ("backup", "archive"):
        if getattr(args, flag) not in (None, False):
            p.error(msgs.INIT_HOME_ONLY.text(flag="--" + flag))
    return run_init(full=args.full)


def in_home(directory: Path) -> bool:
    """Whether `js init` in ``directory`` is for the home: --home named it,
    or ``directory`` is the home or holds it as `.js`."""
    home = paths.home().resolve(strict=False)
    here = directory.resolve(strict=False)
    return paths.home_named() or here == home or (here / ".js").resolve(strict=False) == home


def _text(name: str) -> str:
    """Scaffold file ``name`` as written."""
    found = paths.find(Path("scaffold") / name)
    if found is None:
        raise ValueError(msgs.INIT_TEMPLATE_MISSING.text(path=paths.defaults_dir() / "scaffold" / name))
    return found.read_text(encoding="utf-8")


def _template(name: str) -> Template:
    """Scaffold file ``name`` with `${...}` holes to fill."""
    return Template(_text(name))


def _make_file(path: Path, text: str) -> bool:
    """Create ``path`` holding ``text``; False when something is already there."""
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return False
    return True


def _make_dir(path: Path) -> bool:
    """Create the directory ``path``; False when something is already there."""
    try:
        path.mkdir()
    except FileExistsError:
        return False
    return True


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=False)


def _inside_repository(directory: Path) -> bool:
    probe = _git(directory, "rev-parse", "--is-inside-work-tree")
    return probe.returncode == 0 and probe.stdout.strip() == "true"


def _holder(directory: Path) -> str:
    """The copyright holder: git's user.name here, else the OS user."""
    name = _git(directory, "config", "user.name").stdout.strip()
    return name or getpass.getuser()


class _Report:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.made: list[str] = []
        self.kept: list[str] = []

    def file(self, rel: str, text: str) -> None:
        (self.made if _make_file(self.directory / rel, text) else self.kept).append(rel)

    def dir(self, rel: str) -> bool:
        made = _make_dir(self.directory / rel)
        (self.made if made else self.kept).append(rel + "/")
        return made

    def say(self) -> None:
        if not self.made:
            msgs.say(msgs.INIT_NOTHING_MADE, directory=self.directory, kept=", ".join(self.kept))
            return
        if not self.kept:
            msgs.say(msgs.INIT_MADE, made=", ".join(self.made), directory=self.directory)
            return
        msgs.say(msgs.INIT_MADE_LEFT_ALONE, made=", ".join(self.made), directory=self.directory,
                 kept=", ".join(self.kept))


def _skeleton(report: _Report) -> None:
    """git init outside a repository, then the `.js/` skeleton. The skeleton
    is reported as `.js/` when it was all made or all already there, else
    part by part."""
    directory = report.directory
    if not _inside_repository(directory):
        init = _git(directory, "init", "-q")
        if init.returncode != 0:
            detail = (init.stderr or init.stdout).strip() or f"exit {init.returncode}"
            raise OSError(msgs.GIT_INIT_FAILED.text(path=directory, error=detail))
        report.made.append(".git/")
    layer = directory / ".js"
    fresh = _make_dir(layer)
    if not fresh and layer.is_symlink():
        report.kept.append(".js")
        return
    inner = _Report(layer)
    inner.file("jsrc", "")
    for name in PROJECT_DIRS:
        (layer / name).parent.mkdir(parents=True, exist_ok=True)
        if inner.dir(name):
            _make_file(layer / name / _KEEP, "")
    inner.made += paths.make_layer_links(layer)
    if fresh:
        report.made.append(".js/")
        return
    if not inner.made:
        report.kept.append(".js/")
        return
    report.made += [".js/" + rel for rel in inner.made]
    report.kept += [".js/" + rel for rel in inner.kept]


def run_init(*, full: bool) -> int:
    """`js init`, and with ``full`` `js init --full`, in the current directory."""
    directory = Path.cwd()
    if directory.resolve(strict=False) == paths.user_home().resolve(strict=False):
        msgs.warn(msgs.INIT_IN_USER_HOME, directory=directory)
        return 2
    report = _Report(directory)
    try:
        if full:
            # Read every template before anything is made.
            readme, license_text, gitignore = _template("README.md"), _template("LICENSE"), _text("gitignore")
        _skeleton(report)
        if full:
            report.file("README.md", readme.safe_substitute(title=directory.name or str(directory)))
            report.file("LICENSE", license_text.safe_substitute(
                year=datetime.date.today().year, holder=_holder(directory)))
            report.file(".gitignore", gitignore)
    except (OSError, ValueError) as exc:
        if report.made:
            report.say()
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    report.say()
    return 0


def _agent_yaml(keys: dict, where: Path, *, kind: str | None, description: str | None) -> str:
    """The new agent's agent.yaml: the scaffold as it is when ``keys`` is
    empty, else the scaffold's mapping with ``keys`` set over it. Checked as
    an agent.yaml is when an agent loads; ValueError naming ``where`` on a
    bad key or value."""
    text = _template("agent.yaml").safe_substitute(
        kind=kind or "", description=json.dumps(" ".join(description.split())) if description else "")
    if not keys:
        return text
    try:
        manifest = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise ValueError(f"{where}: {exc}") from exc
    manifest = {**(manifest or {}), **keys}
    persona.manifest_spec(manifest, where)
    return yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True)


def run_init_agent(name: str, *, manifest: dict | None = None, prompt: str = "",
                   kind: str | None = None, description: str | None = None) -> int:
    """`js init agent NAME`: a new agent in the home's agents directory, its
    agent.yaml the scaffold with ``manifest`` set over it and its 01-prompt.md
    holding ``prompt``, empty by default."""
    try:
        rel = paths.agent_path(name)
    except ValueError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    target = paths.global_agents_dir() / rel
    if target.exists() or target.is_symlink():
        msgs.warn(msgs.INIT_AGENT_EXISTS, agent=name, path=target)
        return 1
    try:
        yaml_text = _agent_yaml(manifest or {}, target / "agent.yaml", kind=kind, description=description)
        prompt_text = prompt if not prompt or prompt.endswith("\n") else prompt + "\n"
        if (paths.defaults_dir() / "agents" / rel).is_dir():
            msgs.warn(msgs.INIT_AGENT_SHADOWS_STOCK, agent=name)
        target.mkdir(parents=True)
        _make_file(target / "agent.yaml", yaml_text)
        _make_file(target / "01-prompt.md", prompt_text)
    except FileExistsError:
        msgs.warn(msgs.INIT_AGENT_EXISTS, agent=name, path=target)
        return 1
    except (OSError, ValueError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    msgs.say(msgs.INIT_AGENT_MADE, agent=name, path=target)
    return 0
