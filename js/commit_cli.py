"""`js commit`: snapshot the worktree, then run the commit agent over it."""

from __future__ import annotations

import argparse
import contextlib
import io
import shlex
import shutil
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import (
    command_line,
    commit_helper,
    messages as msgs,
    model_roles,
    prompt_run,
    run_assembly,
    snippets,
)
from .config import InvocationSources, over_chat
from .toolkit import ToolContext

# The agent `js commit` runs.
AGENT = "util/commit"

_OPTIONS = command_line.RUN_OPTION_DESTS - {"quiet"} | {
    "cd", "home", "isolate", "no_isolate", "no_save", "session_key", "last", "loop", "lock"}


def parser() -> argparse.ArgumentParser:
    p = command_line.run_parser("commit", msgs.COMMIT_DESCRIPTION.words(), _OPTIONS)
    p.add_argument("directory", nargs="?", metavar="DIR", help=msgs.COMMIT_OPT_DIR.words())
    p.add_argument("-p", "--prompt", nargs="?", const="-", metavar="TEXT", help=msgs.COMMIT_OPT_PROMPT.words())
    p.add_argument("-s", "--session", metavar="NAME", help=msgs.COMMIT_OPT_SESSION.words())
    p.set_defaults(commit=True)
    return p


def main(argv: list[str]) -> int:
    from . import cli

    return cli.run_command("commit", parser(), argv)


# The snapshots `_snapshot_worktree` keeps in the repository, newest last.
SNAPSHOTS = "refs/js/snapshots"
SNAPSHOTS_KEPT = 10


def _snapshot_worktree(repo_dir: Path) -> str | None:
    """Commit all uncommitted work, untracked files included, to a ref of its
    own before the agent touches the tree, through a copy of the index: the
    branch, the index and the files stay as they are.

    The commit agent can revert files while splitting commits; a snapshot means
    any failure path is recoverable: `git restore -s REF -- FILE`. Returns the
    ref, or None on a clean tree.
    """
    def git(*args: str, **options) -> str:
        return commit_helper.git(*args, repo=repo_dir, write=True, **options).stdout.strip()

    index = repo_dir / git("rev-parse", "--git-path", "index")
    # Beside the index: the one place git can write in its jail.
    with tempfile.TemporaryDirectory(dir=index.parent, prefix="js-snapshot-") as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch, "index"))}
        if index.exists():
            # With its mtime, which git tells a file changed since by.
            shutil.copy2(index, env["GIT_INDEX_FILE"])
        # A file git cannot read must not cost the others their snapshot.
        git("add", "--all", "--ignore-errors", check=False, env=env)
        tree = git("write-tree", env=env)
    # A repository with no commits has no HEAD.
    committed = git("rev-parse", "--quiet", "--verify", "HEAD^{tree}", check=False)
    if tree == (committed or git("mktree", stdin="")):
        return None
    js = {f"GIT_{who}_{what}": "js" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    commit = git("commit-tree", tree, *(("-p", "HEAD") if committed else ()), "-m", "js commit snapshot", env=js)
    ref = f"{SNAPSHOTS}/{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}"
    git("update-ref", ref, commit)
    for old in git("for-each-ref", "--format=%(refname)", SNAPSHOTS).splitlines()[:-SNAPSHOTS_KEPT]:
        git("update-ref", "-d", old)
    return ref


def _on_commit_role(sources: InvocationSources, model: str | None) -> InvocationSources:
    """``sources`` on the `commit` role in place of the open chat's model, when
    the settings give that role a model other than the main chat's and the
    command line names none, in ``model`` (-m) or in ``sources``."""
    if sources.chat is None or model is not None:
        return sources
    settings, asks, _layer = over_chat(sources, Path.cwd())
    roles = {name: entry for name, entry in model_roles.table(settings).items() if name != model_roles.DEFAULT}
    if model_roles.lookup("commit", roles) is None or any(ask.model for ask in asks[len(sources.chat.asks):]):
        return sources
    return replace(sources, extras=("MODEL=commit", *sources.extras))


def run_commit(target: str | None,
                model: str | None = None, debug: bool = False, debug_file: str | None = None,
                session: str | None = None, save: bool = True,
                reasoning: str | None = None,
                extra_context: str | None = None,
                sources: InvocationSources = InvocationSources()) -> int:
    target_dir = Path(target).expanduser() if target else Path.cwd()
    if not target_dir.is_absolute():
        target_dir = Path.cwd() / target_dir
    target_dir = target_dir.resolve(strict=False)
    if not target_dir.exists():
        msgs.warn(msgs.COMMIT_TARGET_MISSING, path=target_dir)
        return 2
    if not target_dir.is_dir():
        msgs.warn(msgs.COMMIT_TARGET_NOT_DIR, path=target_dir)
        return 2


    probe = commit_helper.git("rev-parse", "--is-inside-work-tree", check=False, repo=target_dir)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        init = commit_helper.git("init", "-q", "-b", "main", check=False, repo=target_dir, write=True, tree=target_dir)
        if init.returncode != 0:
            init = commit_helper.git("init", "-q", check=False, repo=target_dir, write=True, tree=target_dir)
        if init.returncode != 0:
            detail = (init.stderr or init.stdout).strip() or f"exit {init.returncode}"
            msgs.warn(msgs.GIT_INIT_FAILED, path=target_dir, error=detail)
            return 1

    try:
        snapshot = _snapshot_worktree(target_dir)
    except Exception as e:  # noqa: BLE001 — a snapshot failure must never block the commit run
        msgs.warn(msgs.SNAPSHOT_FAILED, error=f"{type(e).__name__}: {e}")
    else:
        if snapshot is not None:
            msgs.say(msgs.SNAPSHOT_SAVED, path=snapshot)

    survey_out = io.StringIO()
    survey_err = io.StringIO()
    with contextlib.redirect_stdout(survey_out), contextlib.redirect_stderr(survey_err):
        survey_rc = commit_helper.main(["-C", str(target_dir), "survey"])
    survey = survey_out.getvalue().rstrip()
    if survey_rc != 0:
        detail = survey_err.getvalue().strip() or survey or msgs.SURVEY_EXITED.said(code=survey_rc)
        msgs.warn(msgs.SURVEY_FAILED, path=target_dir, error=detail)
        return 1

    # -P: the agent runs it in the target, whose own `js` package is not js's.
    helper = f'{shlex.quote(sys.executable)} -P -m js.commit_helper -C {shlex.quote(str(target_dir))}'
    helper_stage = f'{helper} stage <file> <hunks|all>'
    helper_survey = f'{helper} survey'
    helper_commit = f'{helper} commit <message-file>'
    prompt = (
        snippets.render('commit-task', DIRECTORY=target_dir, STAGE=helper_stage, COMMIT=helper_commit, SURVEY_COMMAND=helper_survey, SURVEY=survey)
    )
    if extra_context and extra_context.strip():
        prompt += f'\n\nOperator context:\n{extra_context.strip()}'

    return prompt_run.run(
        prompt,
        model=model,
        debug=debug,
        debug_file=debug_file,
        agent=AGENT,
        session=session,
        save=save,
        resume_prefix=f"js commit {target_dir}",
        reasoning=reasoning,
        sources=_on_commit_role(sources, model),
        mode=run_assembly.COMMIT,
        tool_context=ToolContext(cwd=target_dir),
    )

