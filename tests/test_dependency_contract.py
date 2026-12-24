from __future__ import annotations

import re
import tomllib
from importlib import metadata
from pathlib import Path


def _release(version: str) -> tuple[int, ...]:
    """The numeric release part of a version, compared as numbers."""
    return tuple(int(part) for part in re.findall(r"\d+", version.split("+")[0])[:3])


def test_installed_provider_stack_matches_project_constraints():
    project = tomllib.loads(
        (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    dependencies = set(project["project"]["dependencies"])

    expected = {
        "ai": "0.12.0",
        "openai": "3.73.0",
        "anthropic": "1.17.0",
        "httpx2": "2.18.1",
    }
    # the oldest each one js's code works with; the declared floor may be
    # newer, since a dependency bump (`js bump-deps`) raises it to the lock.
    for package, version in expected.items():
        floors = [
            match[1] for dependency in dependencies
            if (match := re.fullmatch(rf"{re.escape(package)}(?:\[[^\]]*\])?>=([^,;\s]+)", dependency))
        ]
        assert floors and _release(floors[0]) >= _release(version), (package, floors)
        assert _release(metadata.version(package)) >= _release(version)
