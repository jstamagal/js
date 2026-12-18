"""Agent manifests to agent.yaml, keeping only tools entries that match a tool.

An old manifest (00-tools.yaml, or 00*.md frontmatter) is rewritten as
agent.yaml beside the prompt. An existing agent.yaml is rewritten only when
one of its tools entries matches nothing. The rewrite keeps the file's lines
and comments: `reasoning_effort:` becomes `reasoning:`, each bare tools entry
NAME becomes `NAME:eager` (the agent listed it, so it is on its boot surface),
and an entry that matches no tool is dropped.

An entry is kept when it is a `tag:` entry, a glob that matches at least one
tool, or a name that is a tool or an agent in the roots being loaded. Matching
is `js.toolkit.policy`'s, over the registry `registry_for_roots` builds, as
`warn_unmatched` does at load time. An entry the policy grammar refuses is kept
for the manifest loader to report.

`scripts/migrate_agents.py` runs it over any agent root.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import yaml

from . import agent_files, messages as msgs, paths, persona
from .toolkit import policy
from .toolkit.registry import registry_for_roots

_KEY_RENAMES = {"reasoning_effort": "reasoning"}
_OLD_KEYS = ("model", "secondary_model", "reasoning_effort", "max_tokens", "sampling", "tools")
_TOP_KEY = re.compile(r"^([A-Za-z_][\w-]*)(\s*):(.*)$")
_LIST_ITEM = re.compile(r"^(\s*)-\s+(.*?)\s*$")
_PLAIN_ENTRY = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_*?:.\-]*$")

Keep = Callable[[str], bool]


def default_roots(*roots: Path) -> tuple[Path, ...]:
    """Every layer's agents directory for the working directory
    (`paths.agent_roots`), then `roots`, each once (by resolved path). These are the
    roots `Config.prompt_roots` loads agents from, so an entry naming a
    project-local agent is not pruned as dead."""
    ordered: list[Path] = []
    seen: set[Path] = set()
    for root in (*paths.agent_roots(), *roots):
        key = root.resolve(strict=False)
        if key not in seen:
            seen.add(key)
            ordered.append(root)
    return tuple(ordered)


# An MCP tool (`<server>__<tool>`) exists only while its server runs; the
# registry built here never holds one, so a match proves nothing.


def tool_matcher(roots: Sequence[Path]) -> Keep:
    """Whether a `noun:modifier` entry matches a tool of the registry for `roots`.
    An MCP entry (`mcp`, an MCP_SERVERS server, anything written `server__tool`)
    or a glob is always kept: neither can be proven dead against this registry,
    and the loader ignores one that matches nothing. Only a plain name that
    names no tool is dropped; an agent is no tool."""
    tools = registry_for_roots(tuple(roots)).tools
    servers = policy.mcp_server_names()

    def keep(entry: str) -> bool:
        try:
            parsed = policy.parse_entry(entry, persona.AGENT_MANIFEST)
        except policy.ToolPolicyError:
            return True
        if parsed.noun == "tag" or policy.MCP_SEP in parsed.noun or policy.names_mcp(parsed.noun, servers):
            return True
        rule = policy.Rule(parsed)
        if parsed.is_glob:
            # A glob that matches nothing today is harmless at load time
            # (warn_unmatched skips globs) and may match a tool added later.
            return True
        return any(rule.matches(tool) for tool in tools)

    return keep


@dataclass
class Result:
    agent_dir: Path
    action: str  # "migrate", "prune", "skip", "error", "none"
    message: str = ""
    manifest_text: str = ""
    dropped: list[str] = field(default_factory=list)


def _convert_entry(raw: Any, keep: Keep) -> str | None:
    """Old selector -> noun:modifier; None for an entry that matches no tool."""
    entry = policy.legacy_entry(raw)
    return entry if keep(entry) else None


def _scalar(entry: str) -> str:
    return entry if _PLAIN_ENTRY.match(entry) else json.dumps(entry)


def _split_comment(text: str) -> tuple[str, str]:
    """Split `value  # comment`; a '#' inside quotes is part of the value."""
    quote = ""
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1].isspace()):
            return text[:i].rstrip(), text[i:]
    return text.rstrip(), ""


def _expected(data: dict[str, Any], dropped: list[str], keep: Keep) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key == "tools" and isinstance(value, list):
            converted = []
            for item in value:
                entry = _convert_entry(item, keep)
                if entry is None:
                    dropped.append(str(item).strip())
                else:
                    converted.append(entry)
            value = converted
        out[_KEY_RENAMES.get(key, key)] = value
    return out


def _rewrite_lines(text: str, keep: Keep) -> str:
    """Line-preserving rewrite of a block-style manifest."""
    out: list[str] = []
    in_tools = False
    for line in text.splitlines():
        top = _TOP_KEY.match(line)
        if top:
            key, space, rest = top.groups()
            in_tools = key == "tools"
            out.append(f"{_KEY_RENAMES.get(key, key)}{space}:{rest}")
            continue
        item = _LIST_ITEM.match(line)
        if in_tools and item:
            indent, body = item.groups()
            value, comment = _split_comment(body)
            parsed = yaml.safe_load(value) if value else value
            entry = _convert_entry(parsed, keep)
            if entry is None:
                continue
            out.append(f"{indent}- {_scalar(entry)}" + (f"  {comment}" if comment else ""))
            continue
        out.append(line)
    return "\n".join(out) + "\n"


def _leading_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            lines.append(line)
        else:
            break
    return "\n".join(lines).strip("\n") + ("\n" if lines else "")


def render_manifest(text: str, data: dict[str, Any], keep: Keep) -> tuple[str, list[str]]:
    """agent.yaml text for a manifest's text and its parsed mapping, and the dropped entries."""
    dropped: list[str] = []
    expected = _expected(data, dropped, keep)
    try:
        rewritten = _rewrite_lines(text, keep)
        if yaml.safe_load(rewritten) == expected:
            return rewritten, dropped
    except yaml.YAMLError:
        pass
    dumped = yaml.safe_dump(expected, sort_keys=False, allow_unicode=True)
    return _leading_comments(text) + dumped, dropped


def _is_manifest_candidate(path: Path) -> bool:
    """A `00*.md` that may hold a legacy frontmatter manifest. Message files
    (`00-user.md`, `00-agent.md`) and benchmark turns (`00-benchmark.md`) are
    their own kinds of file: frontmatter there is content, not settings."""
    return (
        agent_files.is_zero_file(path)
        and not agent_files.is_message_file(path)
        and not agent_files.is_benchmark_file(path)
    )


def _zero_md_with_frontmatter(agent_dir: Path) -> Path | None:
    for path in sorted(agent_dir.glob("*.md")):
        if _is_manifest_candidate(path) and path.read_text(encoding="utf-8").startswith("---"):
            return path
    return None


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())


def _undecodable_name(agent_dir: Path) -> str:
    """The first manifest-ish file in `agent_dir` that is not UTF-8, for the error."""
    for path in sorted(agent_dir.iterdir()):
        if path.name == persona.AGENT_MANIFEST or path.suffix in (".md", ".yaml"):
            try:
                path.read_bytes().decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return path.name
    return agent_dir.name


def _plan_prune(agent_dir: Path, keep: Keep) -> Result:
    manifest = agent_dir / persona.AGENT_MANIFEST
    if not manifest.is_file():
        return Result(agent_dir, "none")
    text = manifest.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        return Result(agent_dir, "error", msgs.AGENT_MIGRATE_BAD_YAML.text(file=manifest.name, error=_one_line(exc)))
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        return Result(agent_dir, "none")
    manifest_text, dropped = render_manifest(text, data, keep)
    if not dropped:
        return Result(agent_dir, "none")
    return Result(agent_dir, "prune", msgs.AGENT_MIGRATE_PRUNED.text(file=manifest.name), manifest_text, dropped)


def plan(agent_dir: Path, keep: Keep, *, _beside_manifest: bool = False) -> tuple[Result, Path | None, str | None]:
    """What migrating one agent dir would do: (result, file rewritten, new md body)."""
    legacy = persona._find_yaml_zero_file(agent_dir)
    frontmatter_md = _zero_md_with_frontmatter(agent_dir)
    if legacy is None and frontmatter_md is None:
        result = _plan_prune(agent_dir, keep)
        return result, (agent_dir / persona.AGENT_MANIFEST if result.action == "prune" else None), None
    if not _beside_manifest and (agent_dir / persona.AGENT_MANIFEST).exists():
        return _plan_both(agent_dir, legacy or frontmatter_md, keep)
    new_body: str | None = None
    if legacy is not None:
        zero_md = [p.name for p in agent_dir.glob("*.md") if _is_manifest_candidate(p)]
        if zero_md:
            return Result(agent_dir, "skip", msgs.AGENT_MIGRATE_ZERO_MD.text(
                files=", ".join(sorted(zero_md)), file=legacy.name)), None, None
        old = legacy
        text = legacy.read_text(encoding="utf-8")
        try:
            data = yaml.safe_load(text) if text.strip() else {}
        except yaml.YAMLError as exc:
            return Result(agent_dir, "error", msgs.AGENT_MIGRATE_BAD_YAML.text(
                file=legacy.name, error=_one_line(exc))), None, None
    else:
        old = frontmatter_md
        md_text = frontmatter_md.read_text(encoding="utf-8")
        try:
            data, new_body = persona.split_frontmatter(frontmatter_md, md_text)
        except ValueError as exc:
            return Result(agent_dir, "error", str(exc)), None, None
        text, _ = persona._frontmatter_source(frontmatter_md, md_text)
    data = data or {}
    if not isinstance(data, dict):
        return Result(agent_dir, "error", msgs.AGENT_MIGRATE_NOT_A_MAPPING.text(file=old.name)), None, None
    unknown = sorted(str(key) for key in data if key not in _OLD_KEYS)
    if unknown:
        return Result(agent_dir, "error", msgs.AGENT_MIGRATE_UNKNOWN_KEYS.text(
            file=old.name, keys=", ".join(unknown))), None, None
    manifest_text, dropped = render_manifest(text, data, keep)
    return Result(agent_dir, "migrate", msgs.AGENT_MIGRATE_CONVERTED.text(file=old.name),
                  manifest_text, dropped), old, new_body


def _plan_both(agent_dir: Path, old: Path, keep: Keep) -> tuple[Result, Path | None, str | None]:
    """agent.yaml and an old manifest side by side. When the old one converts to
    exactly the settings agent.yaml already holds, an earlier run stopped half
    way: finish it (agent.yaml is left byte for byte as it is, the old manifest
    goes or keeps only its body). Anything else is for a person to merge."""
    both = Result(agent_dir, "skip", msgs.AGENT_MIGRATE_BOTH.text(file=old.name)), None, None
    result, legacy, new_body = plan(agent_dir, keep, _beside_manifest=True)
    if result.action != "migrate" or legacy != old:
        return both
    current_text = (agent_dir / persona.AGENT_MANIFEST).read_text(encoding="utf-8")
    try:
        same = yaml.safe_load(result.manifest_text) == yaml.safe_load(current_text)
    except yaml.YAMLError:
        return both
    if not same:
        return both
    try:
        persona.load_agent_manifest(agent_dir / persona.AGENT_MANIFEST)
    except (OSError, ValueError):
        return both
    # manifest_text "" tells _apply not to write agent.yaml.
    return Result(agent_dir, "migrate", msgs.AGENT_MIGRATE_CONVERTED.text(file=old.name),
                  "", result.dropped), old, new_body


def migrate_agent_dir(agent_dir: Path, *, apply: bool = False, keep: Keep | None = None) -> Result:
    """Convert or prune one agent dir. `keep` defaults to the tools of the repo
    prompts, the global agents dir and this agent's own root. A file that cannot
    be read or is not UTF-8 makes this agent an error and touches nothing."""
    keep = keep if keep is not None else tool_matcher(default_roots(agent_dir.parent))
    try:
        fd = os.open(agent_dir, os.O_RDONLY)
    except OSError as exc:
        return Result(agent_dir, "error", _one_line(exc))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _migrate_agent_dir(agent_dir, apply=apply, keep=keep)
    except OSError as exc:
        return Result(agent_dir, "error", _one_line(exc))
    finally:
        os.close(fd)


def _migrate_agent_dir(agent_dir: Path, *, apply: bool, keep: Keep) -> Result:
    try:
        result, old, new_body = plan(agent_dir, keep)
    except UnicodeDecodeError as exc:
        return Result(agent_dir, "error", msgs.AGENT_MIGRATE_BAD_YAML.text(
            file=_undecodable_name(agent_dir), error=_one_line(exc)))
    except OSError as exc:
        return Result(agent_dir, "error", _one_line(exc))
    if result.action not in ("migrate", "prune") or not apply:
        return result
    try:
        return _apply(agent_dir, result, old, new_body)
    except OSError as exc:
        return Result(agent_dir, "error", _one_line(exc))


def _write_atomic(path: Path, data: str | bytes) -> None:
    """Replace `path` with `data` whole: a unique temp file beside it, then
    os.replace. Text is written as UTF-8 with no newline translation."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".migrating", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _apply(agent_dir: Path, result: Result, old: Path, new_body: str | None) -> Result:
    """Write one planned change so that any failure leaves the agent as it was.

    agent.yaml is written whole and checked to load before the old manifest is
    touched; the old manifest is changed last, and if that fails agent.yaml is
    taken back out, so a rerun sees the same legacy agent and tries again.
    """
    manifest = agent_dir / persona.AGENT_MANIFEST
    if not result.manifest_text:
        # Finishing a half-done run: agent.yaml already holds these settings
        # and is the user's file now; only the old manifest changes.
        return _finish_old(result, old, new_body, undo=lambda: None)
    before = manifest.read_bytes() if manifest.exists() else None

    def undo_manifest() -> None:
        if before is None:
            manifest.unlink(missing_ok=True)
        else:
            _write_atomic(manifest, before)

    _write_atomic(manifest, result.manifest_text)
    try:
        persona.load_agent_manifest(manifest)
    except (OSError, ValueError) as exc:
        undo_manifest()
        return Result(agent_dir, "error", msgs.AGENT_MIGRATE_RESTORED.text(file=old.name, error=_one_line(exc)))
    if result.action != "migrate":
        return result
    return _finish_old(result, old, new_body, undo=undo_manifest)


def _finish_old(result: Result, old: Path, new_body: str | None, *, undo: Callable[[], None]) -> Result:
    """Remove the old manifest, or rewrite a frontmatter file to its body alone."""
    try:
        if new_body is not None and new_body.strip():
            _write_atomic(old, new_body.rstrip() + "\n")
        else:
            old.unlink()
    except OSError:
        undo()
        raise
    return result


def migrate_root(root: Path, *, apply: bool = False, keep: Keep | None = None) -> list[Result]:
    """Convert agents throughout `root`. An agent reached through a symlink is
    converted where it lives."""
    keep = keep if keep is not None else tool_matcher(default_roots(root))
    results: list[Result] = []

    def report_error(exc: OSError) -> None:
        results.append(Result(Path(exc.filename) if exc.filename else root, "error", _one_line(exc)))

    links: set[Path] = set()
    for _, agent_dir in paths.walk_agent_dirs(root, on_error=report_error):
        link = next((path for path in (agent_dir, *agent_dir.parents)
                     if path != root and path.is_relative_to(root) and path.is_symlink()), None)
        if link is not None:
            if link not in links:
                links.add(link)
                results.append(Result(link, "skip", msgs.AGENT_MIGRATE_SYMLINK.text(target=link.readlink())))
            continue
        results.append(migrate_agent_dir(agent_dir, apply=apply, keep=keep))
    return results


# The tools that run a program of the agent's choosing. An agent with one of
# them can start any MCP server itself, so `mcp:lazy` gives it nothing new.
RUNS_PROGRAMS = frozenset({"shell", "kernel", "toolbox", "terminal_session", "pi_bash", "task"})
MCP_ENTRY = f"{policy.MCP}:lazy"


def _reached_before(rules: Sequence[policy.Rule]) -> bool:
    """Whether the MCP servers reached an agent with this chain before a tool
    list decided them: an `mcp` entry, else the first glob matching `mcp`,
    decided; nothing naming it let them through to any agent with tools."""
    leaves = [rule for rule in rules if rule.entry.noun != "tag"]
    rule = next((rule for rule in leaves if rule.entry.noun == policy.MCP), None) or next(
        (rule for rule in leaves if rule.entry.is_glob and fnmatchcase(policy.MCP, rule.entry.noun)), None)
    return rule.entry.modifier != "ban" if rule is not None else bool(rules)


def name_mcp(agent_dir: Path, tools: Sequence[Any], *, apply: bool = False) -> Result:
    """Add `mcp:lazy` to the tools of ``agent_dir``'s agent.yaml, keeping its
    lines and comments, when the MCP servers reached the agent before a tool
    list decided them, its list now names nothing of MCP, and it holds a tool
    that runs programs (`RUNS_PROGRAMS`, among ``tools``, js's tools). An
    agent without such a tool is left as it is: its list now means what it
    says. An agent.yaml that is a symlink is changed where it lives."""
    manifest = agent_dir / persona.AGENT_MANIFEST
    if not manifest.is_file():
        return Result(agent_dir, "none")
    try:
        text = manifest.read_text(encoding="utf-8-sig")
        data = yaml.safe_load(text) or {}
        entries = data.get("tools") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not entries:
            return Result(agent_dir, "none")
        rules = policy.expand(entries, policy.load_tools_config(), str(manifest))
    except (OSError, UnicodeDecodeError, yaml.YAMLError, policy.ToolPolicyError) as exc:
        return Result(agent_dir, "error", _one_line(exc))
    reach = policy.McpReach(rules, frozenset(tool.name.lower() for tool in tools))
    servers = policy.mcp_server_names()
    if (not _reached_before(rules) or reach.admits("mcp_resource_read")
            or any(reach.reaches(server) for server in servers)):
        return Result(agent_dir, "none")
    held = {d.tool.name for d in policy.resolve(tools, rules) if d.modifier in ("eager", "lazy")}
    if not held & RUNS_PROGRAMS:
        return Result(agent_dir, "skip", "no tool that runs programs: its list keeps the MCP tools from it")
    lines = text.splitlines()
    last = indent = None
    in_tools = False
    for index, line in enumerate(lines):
        top = _TOP_KEY.match(line)
        if top:
            in_tools = top.group(1) == "tools"
        elif in_tools and (item := _LIST_ITEM.match(line)):
            last, indent = index, item.group(1)
    if last is None:
        return Result(agent_dir, "error", f"tools is not a block list; add {MCP_ENTRY} by hand")
    lines.insert(last + 1, f"{indent}- {MCP_ENTRY}")
    updated = "\n".join(lines) + "\n"
    if (yaml.safe_load(updated) or {}).get("tools") != [*entries, MCP_ENTRY]:
        return Result(agent_dir, "error", f"could not place {MCP_ENTRY}; add it by hand")
    if apply:
        _write_atomic(manifest.resolve(), updated)
    return Result(agent_dir, "mcp", f"{MCP_ENTRY} added to tools", manifest_text=updated)


def name_mcp_root(root: Path, *, apply: bool = False) -> list[Result]:
    """`name_mcp` for every agent under ``root``, each agent.yaml once."""
    tools = registry_for_roots(default_roots(root)).tools
    results: list[Result] = []
    seen: set[Path] = set()
    for _, agent_dir in paths.walk_agent_dirs(root):
        real = (agent_dir / persona.AGENT_MANIFEST).resolve()
        if real in seen:
            continue
        seen.add(real)
        results.append(name_mcp(agent_dir, tools, apply=apply))
    return results
