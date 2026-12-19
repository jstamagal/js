"""The homes and environments the benchmark runs js in. Nothing here reads
or writes the operator's own js home: every run gets a home of its own
under the run's work directory, named to js with ``--home`` (or, in
process, `paths.configure_home`), and a HOME of its own so nothing reads the
operator's dotfiles either.

That HOME is the run's work root, above every directory js runs in: js looks
for a project `.js/` from where it runs up to, not including, $HOME, so it
never climbs out of the run into the operator's own home, whose `~/.js` it
would take as a project layer (and read the operator's settings and MCP
servers from). The run's dotfiles (XDG_*) are in a directory of their own
below it.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import results

HERE = Path(__file__).resolve().parent.parent          # bench/jsmark
REPO = HERE.parent.parent

# Stand-in keys: the search tools and jev need a key set to make a request.
KEYS = ("SERPER_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY", "CONTEXT7_API_KEY", "TYPESAFE_API_KEY")


def jsrc() -> str:
    return "\n".join([
        "set MODEL_CATALOG_AUTO_REFRESH off",
        "set BROWSE_ALLOW_PRIVATE_NETWORK on",
        "",
    ])


def make_home(home: Path) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    (home / "jsrc").write_text(jsrc(), encoding="utf-8")
    return home


def user_home(path: Path) -> Path:
    """The run's dotfiles: a git identity (in its XDG config) and nothing else."""
    git = path / ".config" / "git"
    git.mkdir(parents=True, exist_ok=True)
    (git / "config").write_text("[user]\n\tname = JS Mark\n\temail = jsmark@localhost\n"
                                "[init]\n\tdefaultBranch = main\n", encoding="utf-8")
    return path


def run_root(user: Path) -> Path:
    """The HOME of a process whose dotfiles are in ``user``: the run's work
    root that ``user`` is in (`results.work_root`), above every directory
    the run's js runs in; ``user`` itself when it is outside the work tree."""
    try:
        return results.WORK / user.relative_to(results.WORK).parts[0]
    except (ValueError, IndexError):
        return user


def child_env(js_root: Path, home: Path, user: Path, model_port: int = 0, extra: dict | None = None) -> dict[str, str]:
    """The environment of a process running the js in ``js_root``: none of
    the caller's JS_ variables, the bench's own home, the run's work root as
    HOME (`run_root`) with the dotfiles in ``user``, the scripted model as
    the provider, and the stand-in keys."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("JS_") and k not in KEYS and k not in ("VIRTUAL_ENV", "PYTHONPATH")}
    playwright = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or Path.home() / ".cache" / "ms-playwright")
    env.update({
        "HOME": str(run_root(user)),
        # A bench process this one starts finds the same work tree.
        "JSMARK_WORK": str(results.WORK),
        "XDG_CONFIG_HOME": str(user / ".config"),
        "XDG_CACHE_HOME": str(user / ".cache"),
        "XDG_DATA_HOME": str(user / ".local" / "share"),
        "XDG_STATE_HOME": str(user / ".local" / "state"),
        "PYTHONPATH": os.pathsep.join([str(js_root), str(HERE)]),
        "JS_HOME": str(home),
        "JS_BASE_URL": f"http://127.0.0.1:{model_port or 9}/v1",
        "JS_API_KEY": "jsmark",
        "JS_MODEL": "fake",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TERM": "xterm-256color",
        "JSMARK_PASSED": "through",
    })
    if playwright.is_dir():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(playwright)
    for key in KEYS:
        env[key] = "jsmark-standin-key"
        env[f"JS_{key}"] = "jsmark-standin-key"
    env.update(extra or {})
    return env
