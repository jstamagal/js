"""Read-only validation of configuration, agent prompts, and reachable skills."""
from __future__ import annotations

import argparse
import contextlib
import sys
from pathlib import Path

from . import (
    agent_catalog,
    listings,
    paths,
    persona,
    run_assembly,
    setting_layers,
    settings,
    skills,
)
from .config import validate_agent_id
from .toolkit import policy


def run_verify(args: argparse.Namespace) -> int:
    """`js --verify [AGENT]`: each error on stderr and a count, or with --json one
    {ok, errors} object. Exits 1 when there is an error."""
    errors = verify(args.verify or None)
    if args.json:
        listings.print_json({'ok': not errors, 'errors': errors})
    else:
        for error in errors:
            print(error, file=sys.stderr)
        print(f'Verification: {len(errors)} error(s).')
    return int(bool(errors))


def verify(agent: str | None = None) -> list[str]:
    """Every error of the configuration: the config layers (settings files
    and jsrc files), tools.yaml, each agent's problems as the agent catalog
    finds them (`js.agent_catalog`), the --tools entries, and the reachable
    skills. ``agent`` checks that one agent and skips the config layers."""
    errors: list[str] = []
    home = paths.home()
    project = Path.cwd()
    roots = paths.agent_roots(project)

    def check(path, action):
        try:
            action()
        except (ValueError, OSError) as exc:
            errors.append(f'{path}: {exc}')

    try:
        config = policy.load_tools_config()
        for name, entries in config.tags.items():
            policy.expand(entries, config, f'tag:{name}')
    except ValueError as exc:
        errors.append(str(exc))

    if agent:
        validate_agent_id(agent)
        agent_ids = [agent]
    else:
        setup_dirs = ((home,) if paths.uses_home(project) else ()) + paths.project_dirs(project)
        configs = {paths.defaults_dir() / 'settings.json'}
        for directory in setup_dirs:
            configs.update((directory / 'jsrc', *directory.glob('jsrc.*'), *directory.glob('settings*.json')))
        for path in sorted(configs):
            if path.is_file():
                def validate_config(path=path):
                    errors.extend(setting_layers.load_config_files([path], settings.seed_defaults()))
                check(path, validate_config)
        agent_ids = None

    provider = None
    # With no settled provider, a pinned model must name one.
    with contextlib.suppress(Exception):
        cfg = run_assembly.from_env(None, save_session=False)
        provider = cfg.provider_id
        try:
            persona.check_tools_option(cfg)
        except ValueError as exc:
            errors.append(str(exc))
    for entry in agent_catalog.entries(roots, names=agent_ids, provider=provider):
        errors.extend(f'{entry.directory}: {problem.detail}' for problem in entry.problems)

    global_skills = (paths.global_skills_dir(),) if paths.uses_home(project) else ()
    skill_roots = (skills.BUILTIN_SKILLS_DIR, *global_skills, *paths.project_skill_dirs(project))
    for root in skill_roots:
        for path in skills._skill_paths(root):
            check(path, lambda path=path: skills._index_skill(path, 'verify'))
    return errors
