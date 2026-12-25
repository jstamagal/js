"""`js agents`: the agent catalog (`js.agent_catalog`), one agent whole, and a
new one.

`js init agent NAME`, or `js agents new NAME`, makes an agent in the home: an agent.yaml from
`defaults/etc/scaffold/` (a home `etc/scaffold/` file replaces it) and an empty
01-prompt.md. Flags set manifest keys and `-p` sets the prompt; `-j` takes the
agent definition as one JSON object. Nothing that exists is written to."""
from __future__ import annotations

import argparse
import contextlib
import json
from collections.abc import Callable
from pathlib import Path

import yaml

from . import (
    agent_catalog,
    agent_files,
    cli,
    config,
    init_cli,
    init_home,
    listings,
    messages as msgs,
    paths,
    persona,
)
from .toolkit import policy


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js agents", allow_abbrev=False, usage=msgs.AGENTS_COMMAND_USAGE.words(),
                            description=msgs.AGENTS_DESCRIPTION.words(), epilog=msgs.AGENTS_EPILOG.words(),
                            formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("filter", nargs="?", default="", metavar="FILTER", help=msgs.AGENTS_OPT_FILTER.words())
    p.add_argument("--json", action="store_true", help=msgs.AGENTS_OPT_JSON.words())
    return p


def show_parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js agents show", allow_abbrev=False, description=msgs.AGENTS_SHOW_DESCRIPTION.words())
    p.add_argument("name", metavar="NAME", help=msgs.AGENTS_SHOW_OPT_NAME.words())
    p.add_argument("--json", action="store_true", help=msgs.AGENTS_SHOW_OPT_JSON.words())
    return p


def new_parser(command: str = "js agents new") -> argparse.ArgumentParser:
    """`js init agent [-t TOOLS] [-m MODEL] ... [-p PROMPT] NAME`, or `js init agent -j JSON`,
    under the name ``command``."""
    p = msgs.ArgumentParser(prog=command, allow_abbrev=False,
                            description=msgs.AGENTS_NEW_DESCRIPTION.words(),
                            epilog=msgs.AGENTS_NEW_EPILOG.words(command=command))
    p.add_argument("name", metavar="NAME", nargs="?", help=msgs.AGENTS_NEW_OPT_NAME.words())
    p.add_argument("-t", "--tools", metavar="LIST", help=msgs.AGENTS_NEW_OPT_TOOLS.words())
    p.add_argument("-m", "--model", help=msgs.AGENTS_NEW_OPT_MODEL.words())
    p.add_argument("--secondary-model", metavar="MODEL", help=msgs.AGENTS_NEW_OPT_SECONDARY_MODEL.words())
    p.add_argument("-r", "--reasoning", metavar="EFFORT", help=msgs.AGENTS_NEW_OPT_REASONING.words())
    p.add_argument("--max-tokens", metavar="N", type=int, help=msgs.AGENTS_NEW_OPT_MAX_TOKENS.words())
    p.add_argument("-p", "--prompt", help=msgs.AGENTS_NEW_OPT_PROMPT.words())
    p.add_argument("-j", "--json", metavar="JSON", help=msgs.AGENTS_NEW_OPT_JSON.words())
    p.add_argument("--kind", choices=agent_files.AGENT_KINDS, help=msgs.AGENTS_NEW_OPT_KIND.words())
    p.add_argument("--description", metavar="TEXT", help=msgs.AGENTS_NEW_OPT_DESCRIPTION.words())
    return p


# `js init agent` flags that set the agent.yaml key of the same name.
_MANIFEST_FLAGS = ("tools", "model", "secondary_model", "reasoning", "max_tokens")


def _order(args: argparse.Namespace, p: argparse.ArgumentParser) -> tuple[str, dict, str]:
    """The agent name, the agent.yaml keys to set and the prompt text a
    `js init agent` command line asks for. `-j` carries the whole order: the
    agent under `agent` (or NAME), the prompt under `prompt`, and agent.yaml
    keys as they are, `tools` a list of entries as in agent.yaml; no other
    flag goes with it."""
    if args.json is None:
        if args.name is None:
            p.error(msgs.AGENTS_NEW_NAME_MISSING.text())
        keys = {key: value for key in _MANIFEST_FLAGS if (value := getattr(args, key)) is not None}
        if "tools" in keys:
            # `-t "*:ban, shell fetch:lazy"`: the tool policy's one-line list,
            # written to agent.yaml entry by entry as typed.
            try:
                keys["tools"] = list(policy.parse_text(keys["tools"], "-t"))
            except policy.ToolPolicyError as exc:
                p.error(str(exc))
        return args.name, keys, args.prompt or ""
    others = ["-p" if dest == "prompt" else "--" + dest.replace("_", "-")
              for dest in ("prompt", "kind", "description", *_MANIFEST_FLAGS) if getattr(args, dest) is not None]
    if others:
        p.error(msgs.AGENTS_NEW_JSON_ALONE.text(flags=", ".join(others)))
    try:
        order = json.loads(args.json)
    except json.JSONDecodeError as exc:
        p.error(msgs.AGENTS_NEW_JSON_INVALID.text(error=exc))
    if not isinstance(order, dict):
        p.error(msgs.AGENTS_NEW_JSON_NOT_OBJECT.text())
    keys = dict(order)
    name = keys.pop("agent", None)
    if name is None:
        name = args.name
    elif args.name is not None and args.name != name:
        p.error(msgs.AGENTS_NEW_JSON_NAME_DIFFERS.text(name=args.name, agent=name))
    if not isinstance(name, str) or not name:
        p.error(msgs.AGENTS_NEW_NAME_MISSING.text())
    prompt = keys.pop("prompt", "")
    if not isinstance(prompt, str):
        p.error(msgs.AGENTS_NEW_JSON_PROMPT_NOT_TEXT.text())
    return name, keys, prompt


def subcommands() -> dict[str, argparse.ArgumentParser]:
    return {"show": show_parser(), "new": new_parser()}


def new(argv: list[str], command: str) -> int:
    """`js init agent ...` and `js agents new ...`, the one typed being ``command``."""
    p = new_parser(command)
    args = p.parse_args(argv)
    name, keys, prompt = _order(args, p)
    return make(name, manifest=keys, prompt=prompt, kind=args.kind, description=args.description)


def main(argv: list[str]) -> int:
    if argv[:1] == ["new"]:
        return new(argv[1:], "js agents new")
    if argv[:1] == ["show"]:
        args = show_parser().parse_args(argv[1:])
        return _show(args.name, as_json=args.json)
    args = parser().parse_args(argv)
    return print_list(args.filter, _config, as_json=args.json)


def _config() -> config.Config:
    """The Config a run here would have."""
    cli.enter_run_directory(None)
    return config.from_env(save_session=False, sources=config.invocation())


def _entries(run_config: Callable[[], config.Config], names: list[str] | None = None) -> list[agent_catalog.Entry]:
    """The catalog as a run on `run_config()` would find it: its provider is
    the one a pinned model without a prefix goes to."""
    provider = settings = None
    with contextlib.suppress(Exception):  # a listing with no settled provider still lists
        cfg = run_config()
        provider, settings = cfg.provider_id, cfg.settings
    return agent_catalog.entries(names=names, provider=provider, settings=settings)


def print_list(text: str, run_config: Callable[[], config.Config], *, as_json: bool) -> int:
    """`js --list-agents [FILTER]` and `js agents [FILTER]`: the agents ``text``
    keeps, as a table grouped by namespace or one {agents: [...]} object. A
    filter no agent matches exits 1."""
    terms = agent_catalog.parse_filter(text)
    entries = [entry for entry in _entries(run_config) if agent_catalog.matches(entry, terms)]
    if as_json:
        listings.print_json({"agents": [entry.as_json() for entry in entries]})
    elif entries:
        _print_catalog(entries)
    if terms and not entries:
        msgs.warn(msgs.CATALOG_NO_MATCH, filter=text)
        return 1
    return 0


def _show(name: str, *, as_json: bool) -> int:
    if name not in paths.agent_names():
        msgs.warn(msgs.CATALOG_NO_MATCH, filter=name)
        return 1
    [entry] = _entries(_config, [name])
    files = _files(entry)
    if as_json:
        return listings.print_json({**entry.as_json(), "files": files})
    health = msgs.CATALOG_HEALTHY if entry.healthy else msgs.CATALOG_UNHEALTHY
    rows = [
        (msgs.AGENTS_SHOW_KIND, _kind_cell(entry)),
        (msgs.AGENTS_SHOW_HEALTH, health.words()),
        (msgs.AGENTS_SHOW_LAYER, entry.layer),
        (msgs.AGENTS_SHOW_PATH, str(entry.directory)),
        *((msgs.AGENTS_SHOW_SHADOWS, str(path)) for path in entry.shadows),
        (msgs.AGENTS_SHOW_FILES, "  ".join(files)),
        (msgs.AGENTS_SHOW_MODEL, entry.model),
        (msgs.AGENTS_SHOW_TOOLS, "  ".join(entry.tools)),
        (msgs.AGENTS_SHOW_BENCHMARKS, str(entry.benchmarks or "")),
    ]
    print(entry.name)
    if entry.description:
        print(entry.description)
    print()
    width = max(len(label.words()) for label, _value in rows)
    for label, value in rows:
        print(f"{label.words().ljust(width)}  {value or '-'}")
    _print_findings(entry)
    return 0


def _files(entry: agent_catalog.Entry) -> list[str]:
    """What the agent's directory holds, a directory with a / after it."""
    if entry.directory.is_symlink() and paths.links_into_network_mount(entry.directory):
        return []
    try:
        return [path.name + ("/" if path.is_dir() else "") for path in sorted(entry.directory.iterdir())]
    except OSError:
        return []


def _print_findings(entry: agent_catalog.Entry) -> None:
    """A problem is a `!` line; what could not be checked is a `?` line."""
    for problem in entry.problems:
        print(f"    ! {problem.detail}")
    for note in entry.notes:
        print(f"    ? {note}")


def _kind_cell(entry: agent_catalog.Entry) -> str:
    if not entry.kind:
        return "-"
    return entry.kind if entry.kind_declared else f"({entry.kind})"


def _print_catalog(entries: list[agent_catalog.Entry]) -> None:
    """The catalog as a table: the top-level agents, then each namespace's
    under a heading. A kind in parentheses comes from the agent's files, not
    its agent.yaml. What is wrong with an agent stands under it."""
    headings = tuple(msgs.CATALOG_HEADINGS.text().split())
    rows = [(entry.name, _kind_cell(entry), entry.layer,
             (msgs.CATALOG_HEALTHY if entry.healthy else msgs.CATALOG_UNHEALTHY).text(),
             entry.description or "-") for entry in entries]
    widths = [max(len(value) for value in column) for column in zip(headings, *rows, strict=False)]

    def line(values) -> str:
        cells = [value.ljust(width) for value, width in zip(values[:-1], widths, strict=False)]
        return "  ".join([*cells, values[-1]])

    families: dict[str, list[tuple[agent_catalog.Entry, tuple]]] = {}
    for entry, row in zip(entries, rows, strict=True):
        families.setdefault(entry.name.partition(paths.AGENT_SEP)[0] if entry.namespace else "", []).append((entry, row))
    print(line(headings))
    for family in sorted(families):
        if family:
            print()
            print(msgs.CATALOG_NAMESPACE.text(namespace=family, count=len(families[family])))
        for entry, row in families[family]:
            print(line(row))
            _print_findings(entry)
    print()
    print(msgs.CATALOG_SUMMARY.text(
        count=len(entries), healthy=sum(entry.healthy for entry in entries),
        unhealthy=sum(not entry.healthy for entry in entries),
        undescribed=sum(not entry.description for entry in entries)))


def _agent_yaml(keys: dict, where: Path, *, kind: str | None, description: str | None) -> str:
    """The new agent's agent.yaml: the scaffold as it is when ``keys`` is
    empty, else the scaffold's mapping with ``keys`` set over it. Checked as
    an agent.yaml is when an agent loads; ValueError naming ``where`` on a
    bad key or value."""
    text = init_cli.template("agent.yaml").safe_substitute(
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


def make(name: str, *, manifest: dict | None = None, prompt: str = "",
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
        msgs.warn(msgs.AGENTS_NEW_EXISTS, agent=name, path=target)
        return 1
    try:
        yaml_text = _agent_yaml(manifest or {}, target / "agent.yaml", kind=kind, description=description)
        prompt_text = prompt if not prompt or prompt.endswith("\n") else prompt + "\n"
        if (paths.stock_agents_dir() / rel).is_dir():
            msgs.warn(msgs.AGENTS_NEW_SHADOWS_STOCK, agent=name)
        target.mkdir(parents=True)
        init_home.make_file(target / "agent.yaml", yaml_text)
        init_home.make_file(target / "01-prompt.md", prompt_text)
    except FileExistsError:
        msgs.warn(msgs.AGENTS_NEW_EXISTS, agent=name, path=target)
        return 1
    except (OSError, ValueError) as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    msgs.say(msgs.AGENTS_NEW_MADE, agent=name, path=target)
    return 0
