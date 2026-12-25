"""CLI Mark: every way js is started and every js command, each a process
of its own against a home the benchmark prepares.

The options come from js: the main parser (`command_line.parser`) and each
command's own (`commands.COMMANDS`, each module's ``parser``). A case is a
command line from the table below; the completeness test fails for any
option string or command no case's command line names.

A case's time is its process's start to its exit, less the time the scripted
model spent answering it (each case slot has a scripted model of its own, so
its log holds only that case's requests). Cases run in parallel slots on the
``full`` profile (CLI_SLOTS) and one at a time under a profile that limits
the cores. Each case runs CASE_SAMPLES times a run. The deep chat is resumed
in one case only: by name, by key and by --last find it alike, as the
standard chat's cases time.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .. import (
    cases as case_mod,
    chat,
    counters,
    data,
    homes,
    jsapi,
    model as model_mod,
    profiles,
    results,
    score,
)
from ..cases import matches, slug

CLI_SLOTS = 8
CASE_SAMPLES = 1
DEEP_TIMEOUT_S = 900.0     # 0d9fbf24 takes minutes to resume the deep chat
TRACEBACK = "Traceback (most recent call last)"

MODELS_DEV = {"jsmark": {"id": "jsmark", "name": "JS Mark", "env": [], "npm": "@ai-sdk/openai-compatible",
                         "doc": "https://example.invalid", "models": {"fake": {
                             "id": "fake", "name": "fake", "attachment": False, "reasoning": False,
                             "tool_call": True, "temperature": True, "release_date": "2026-01-01",
                             "last_updated": "2026-01-01", "open_weights": False,
                             "modalities": {"input": ["text"], "output": ["text"]},
                             "cost": {"input": 0, "output": 0}, "limit": {"context": 100000, "output": 4096}}}}}

STUB = "#!/bin/sh\n# JS Mark stand-in: records its arguments, changes nothing.\necho \"$0 $*\" >> \"$JSMARK_STUB_LOG\"\n{body}\n"


@dataclass
class Slot:
    """One parallel lane: its scripted model and its directories."""

    index: int
    port: int
    log: Path
    root: Path
    proc: subprocess.Popen | None = None
    n: int = 0
    cost: tuple[int, int] = (0, 0)      # what the last sample cost js, in a run that counts

    @property
    def tag(self) -> str:
        """For a name no other case and no other run used: the runs share the template homes."""
        return f"{self.root.parent.name}-{self.index}-{self.n}"

    def fresh(self, name: str) -> Path:
        self.n += 1
        path = self.root / f"{name}-{self.n}"
        if path.exists():
            shutil.rmtree(path)
        return path


@dataclass
class Setup:
    """What every case can use: the prepared template homes, the project,
    the files, the stand-ins."""

    bench: object
    root: Path
    full: Path
    empty: Path
    user: Path
    project: Path
    repo: Path
    files: Path
    stubs: Path
    models_dev: Path
    standard_key: str = ""


@dataclass
class CliCase:
    test: str
    name: str
    argv: Callable[[Setup, Slot, Path], list[str]]     # (setup, slot, home) -> js arguments after --home
    stdin: str | None = None
    exits: tuple[int, ...] = (0,)
    contains: str = ""
    home: str = "full"           # full, empty: a copy of that template for the case
    # A fresh copy of the home each sample, for a case that changes the home
    # (its config, its catalog, its layout) or resumes one of its chats, so no
    # case sees another's changes or waits on another's lock. A run that only
    # adds a chat of its own does not need one: a new chat is claimed by mkdir.
    copy_home: bool = False
    named_home: bool = True      # --home on the command line; False names it by JS_HOME only
    cwd: str = "project"         # project, repo, files, home, scratch
    samples: int = CASE_SAMPLES
    timeout: float = 120.0
    pty: bool = False            # the REPL on a pty, to its first prompt
    env: dict = field(default_factory=dict)
    prepare: Callable[[Setup, Slot, Path, Path], None] | None = None   # (setup, slot, home, cwd)
    check: Callable[[str], str] | None = None     # stdout -> "" when right, else why not
    check_files: Callable[[Path, list[str]], str] | None = None  # home and command arguments -> outcome
    sample_traceback: bool = False                # stdout deliberately illustrates a traceback

    @property
    def id(self) -> str:
        return f"cli.{self.test}/{self.name}"


def messages_between(low: int, high: int) -> Callable[[str], str]:
    """The scripted model was sent between ``low`` and ``high`` messages: the
    resumed chat is the one meant."""
    import re

    def check(stdout: str) -> str:
        found = re.search(r"jsmark-answer m=(\d+)", stdout)
        if found is None:
            return f"no answer: {stdout[-200:]!r}"
        count = int(found[1])
        return "" if low <= count <= high else f"the model was sent {count} messages, not {low} to {high}"
    return check


# The subagent the commands name by id: written into the full home by
# `prepare` (no stock agent runs on the scripted model, since each names a
# model of its own), under a directory so its id has a `/` as stock ids do.
WORKER = "jsmark/worker"


def P(*words: str) -> Callable:
    """A fixed command line."""
    return lambda s, slot, home: list(words)


def run_prompt(*words: str) -> Callable:
    """A -p run of ``words`` and the default prompt."""
    return lambda s, slot, home: [*words, "-p", "jsmark cli prompt"]


# ------------------------------------------------------------------ the table

SAMPLING = ("temperature", "top_p", "top_k", "min_p", "top_n_sigma", "repetition_penalty", "presence_penalty",
            "xtc_probability", "xtc_threshold", "dry_multiplier", "dry_base", "dry_allowed_length",
            "dry_penalty_last_n", "dry_sequence_breakers")
SAMPLING_VALUES = {"top_k": "40", "dry_allowed_length": "2", "dry_penalty_last_n": "64",
                   "dry_sequence_breakers": '["\\n"]'}


def print_cases(setup_values: dict) -> list[CliCase]:
    T = "print"
    url = lambda s, slot, home: ["-u", f"openai+http://fake@127.0.0.1:{slot.port}/v1"]  # noqa: E731
    out = [
        CliCase(T, "text", run_prompt(), contains="jsmark-answer"),
        CliCase(T, "text-long", P("--prompt", "jsmark cli prompt"), contains="jsmark-answer"),
        CliCase(T, "stdin", P("-p", "-"), stdin="jsmark from stdin\n", contains="jsmark-answer"),
        CliCase(T, "stdin-implied", P("-p"), stdin="jsmark from stdin\n", contains="jsmark-answer"),
        CliCase(T, "pipe-and-prompt", run_prompt(), stdin="piped text for the prompt\n" * 200,
                contains="jsmark-answer"),
        CliCase(T, "file", lambda s, slot, home: ["-f", str(s.files / "text-100k.txt"), "-p", "summarize"],
                contains="jsmark-answer"),
        CliCase(T, "files", lambda s, slot, home: ["-f", str(s.files / "text-1k.txt"), "--file",
                                                   str(s.files / "image.png"), "-p", "look"], contains="jsmark-answer"),
        CliCase(T, "agent", run_prompt("-a", WORKER), contains="jsmark-answer"),
        CliCase(T, "agent-long", run_prompt("--agent", "slim"), contains="jsmark-answer"),
        CliCase(T, "model", run_prompt("-m", "fake"), contains="jsmark-answer"),
        CliCase(T, "model-long", run_prompt("--model", "fake"), contains="jsmark-answer"),
        CliCase(T, "url", lambda s, slot, home: [*url(s, slot, home), "-p", "x"], contains="jsmark-answer"),
        CliCase(T, "url-long", lambda s, slot, home: ["--url", f"openai+http://fake@127.0.0.1:{slot.port}/v1", "-p", "x"],
                contains="jsmark-answer"),
        CliCase(T, "cd", lambda s, slot, home: ["-C", str(s.project / "sub"), "-p", "x"], contains="jsmark-answer"),
        CliCase(T, "max-out", run_prompt("--max-out", "200"), contains="jsmark-answer"),
        CliCase(T, "cap", run_prompt("--cap", "10m", "--cap", "1M"), contains="jsmark-answer"),
        CliCase(T, "reasoning", run_prompt("-r", "low"), contains="jsmark-answer"),
        CliCase(T, "reasoning-long", run_prompt("--reasoning", "high"), contains="jsmark-answer"),
        CliCase(T, "template-kwargs", run_prompt("--template-kwargs", "enable_thinking=false"), contains="jsmark-answer"),
        CliCase(T, "system-prompt-file", lambda s, slot, home: ["--system-prompt-file", str(s.files / "pages.md"),
                                                                "-p", "x"], contains="jsmark-answer"),
        CliCase(T, "system-prompt", run_prompt("--system-prompt", "You are the JS Mark."), contains="jsmark-answer"),
        CliCase(T, "you-are", run_prompt("--you-are"), contains="jsmark-answer"),
        CliCase(T, "you-are-text", run_prompt("--you-are", "a terse helper"), contains="jsmark-answer"),
        CliCase(T, "append-system-prompt", run_prompt("--append-system-prompt", "one", "--append-system-prompt", "two"),
                contains="jsmark-answer"),
        CliCase(T, "no-env", run_prompt("--no-env"), contains="jsmark-answer"),
        CliCase(T, "chat", run_prompt("--chat"), contains="jsmark-answer"),
        CliCase(T, "tools", run_prompt("--tools", "read,shell"), contains="jsmark-answer"),
        CliCase(T, "no-tools", run_prompt("--no-tools"), contains="jsmark-answer"),
        CliCase(T, "pi", run_prompt("--pi"), contains="jsmark-answer"),
        CliCase(T, "pi-strict", run_prompt("--pi-strict"), contains="jsmark-answer"),
        CliCase(T, "no-agents-md", run_prompt("--no-agents-md"), contains="jsmark-answer"),
        CliCase(T, "no-skills", run_prompt("--no-skills"), contains="jsmark-answer"),
        CliCase(T, "no-mcp", run_prompt("--no-mcp"), contains="jsmark-answer"),
        CliCase(T, "bare", run_prompt("--bare"), contains="jsmark-answer"),
        CliCase(T, "inline-code-off", run_prompt("--im-a-pussy"), contains="jsmark-answer"),
        CliCase(T, "no-shell-history", run_prompt("-i"), contains="jsmark-answer"),
        CliCase(T, "no-shell-history-long", run_prompt("--no-shell-history"), contains="jsmark-answer"),
        CliCase(T, "no-save", run_prompt("-n"), contains="jsmark-answer"),
        CliCase(T, "no-save-long", run_prompt("--no-save"), contains="jsmark-answer"),
        CliCase(T, "quiet", run_prompt("-q"), contains="jsmark-answer"),
        CliCase(T, "quiet-long", run_prompt("--quiet"), contains="jsmark-answer"),
        CliCase(T, "debug", run_prompt("-d"), contains="jsmark-answer"),
        CliCase(T, "debug-long", run_prompt("--debug"), contains="jsmark-answer"),
        CliCase(T, "debug-file", lambda s, slot, home: ["--debug-file", str(slot.fresh("debug")) + ".log", "-p", "x"],
                contains="jsmark-answer"),
        CliCase(T, "stats-json", lambda s, slot, home: ["--stats-json", str(slot.fresh("stats")) + ".json", "-p", "x"],
                contains="jsmark-answer"),
        CliCase(T, "stats-csv", lambda s, slot, home: ["--stats-csv", str(slot.fresh("stats")) + ".csv", "-p", "x"],
                contains="jsmark-answer"),
        CliCase(T, "extra", run_prompt("--extra", "SHELL_LIVE_LINES_MAX=4"), contains="jsmark-answer"),
        CliCase(T, "preset", run_prompt("--preset", "jsmark"), contains="jsmark-answer"),
        CliCase(T, "no-local-config", run_prompt("--no-local-config"), contains="jsmark-answer"),
        CliCase(T, "no-global-config", run_prompt("--no-global-config"), contains="jsmark-answer"),
        CliCase(T, "isolate", run_prompt("--isolate"), contains="jsmark-answer"),
        CliCase(T, "no-isolate", run_prompt("--no-isolate"), contains="jsmark-answer"),
        CliCase(T, "loop", run_prompt("--loop", "2"), contains="jsmark-answer"),
        CliCase(T, "lock", run_prompt("--lock"), contains="jsmark-answer"),
        CliCase(T, "tool-rounds", lambda s, slot, home: ["-p", "jsmark:calls rounds=5 b64=" + model_mod.encode(
            {"name": "read", "arguments": {"file_path": str(s.files / "text-1k.txt")}})], contains="jsmark-done"),
        CliCase(T, "long-answer", P("-p", "jsmark:answer n=2000 kind=plain"),
                contains="jsmark-end"),
    ]
    for name in SAMPLING:
        flag = "--" + name.replace("_", "-")
        out.append(CliCase(T, f"sampling-{slug(name)}", run_prompt(flag, SAMPLING_VALUES.get(name, "0.5")),
                           contains="jsmark-answer"))
    return out


def json_cases() -> list[CliCase]:
    T = "json"
    tool = lambda s: "jsmark:calls rounds=3 b64=" + model_mod.encode(  # noqa: E731
        {"name": "shell", "arguments": {"command": "echo jsmark-json"}})
    return [
        CliCase(T, "json", run_prompt("--json"), contains='"answer": "jsmark-answer'),
        CliCase(T, "json-stream", run_prompt("--json-stream"), contains="jsmark-answer"),
        CliCase(T, "json-tools", lambda s, slot, home: ["--json", "-p", tool(s)], contains="jsmark-done"),
        CliCase(T, "json-stream-tools", lambda s, slot, home: ["--json-stream", "-p", tool(s)], contains="tool_result"),
        CliCase(T, "json-stream-long", P("--json-stream", "-p", "jsmark:answer n=1000"), contains="jsmark-end"),
        CliCase(T, "json-stdin", P("--json", "-p", "-"), stdin="jsmark json stdin\n", contains="jsmark-answer"),
    ]


def listing_cases() -> list[CliCase]:
    T = "listings"
    out = [
        CliCase(T, "agents", P("agents")),
        CliCase(T, "agents-filter", P("agents", "*/worker"), contains=WORKER),
        CliCase(T, "agents-json", P("agents", "--json"), contains=WORKER),
        CliCase(T, "agents-filter-json", P("agents", "jsmark/", "--json"), contains=WORKER),
        CliCase(T, "agents-filter-none", P("agents", "zz-no-such-agent", "--json"), exits=(1,)),
        CliCase(T, "models", P("models")),
        CliCase(T, "models-provider", P("models", "openai-compatible"), exits=(0, 1)),
        CliCase(T, "models-json", P("models", "--json")),
        CliCase(T, "models-provider-json", P("models", "openai-compatible", "--json"), exits=(0, 1)),
        CliCase(T, "sessions-json", P("sessions", "--json"), contains="jsmark-standard"),
        CliCase(T, "providers-json", P("providers", "--json")),
        CliCase(T, "logins-json", P("auth", "list", "--json")),
        CliCase(T, "sessions-empty-home", P("sessions", "--json"), home="empty"),
        CliCase(T, "agents-empty-home", P("agents", "--json"), home="empty"),
    ]
    if jsapi.commands_were_flags():
        # what draws a table now was a picker that needs a terminal, or needed --json: each says so and exits 2
        return out + [CliCase(T, f"{name}-text", P(*words), exits=(2,))
                      for name, words in (("sessions", ["sessions"]), ("providers", ["providers"]), ("logins", ["auth", "list"]))]
    return out + [
        CliCase(T, "sessions-table", P("sessions"), contains="jsmark-standard"),
        CliCase(T, "providers-table", P("providers")), CliCase(T, "logins-table", P("auth", "list")),
        CliCase(T, "models-names", P("models", "names", "--json"), contains="opus"),
        CliCase(T, "models-help", P("models", "-h")), CliCase(T, "models-help-long", P("models", "--help")),
        CliCase(T, "models-extra", P("models", "--extra", "MODEL=opus")),
        CliCase(T, "models-preset", P("models", "--preset", "jsmark")),
        CliCase(T, "models-no-local-config", P("models", "--no-local-config")),
        CliCase(T, "models-no-global-config", P("models", "--no-global-config"), exits=(0, 1)),
        CliCase(T, "sessions-words", P("sessions", "dir:/", "mode:repl"), exits=(0, 1)),
        CliCase(T, "sessions-words-json", P("sessions", "dir:/", "--json")),
        CliCase(T, "sessions-show", P("sessions", "show", "jsmark-standard"), contains="jsmark-standard"),
        CliCase(T, "sessions-show-json", P("sessions", "show", "jsmark-standard", "--json"),
                contains="jsmark-standard"),
        CliCase(T, "sessions-show-none", P("sessions", "show", "zz-no-such-chat"), exits=(1,)),
        CliCase(T, "sessions-rename", P("sessions", "rename", "jsmark-standard", "a", "title"), copy_home=True),
        # no terminal, so the picker says so and exits 2
        CliCase(T, "sessions-search", P("sessions", "search", "x"), exits=(2,)),
        CliCase(T, "sessions-help", P("sessions", "--help")),
        *(CliCase(T, f"sessions-{word}-help", P("sessions", word, "--help"))
          for word in ("search", "show", "rename")),
        CliCase(T, "agents-help", P("agents", "--help")),
        CliCase(T, "agents-show", P("agents", "show", WORKER), contains=WORKER),
        CliCase(T, "agents-show-json", P("agents", "show", WORKER, "--json"), contains="01-"),
        CliCase(T, "agents-show-none", P("agents", "show", "zz-no-such-agent"), exits=(1,)),
        CliCase(T, "agents-show-help", P("agents", "show", "--help")),
    ]


def command_cases() -> list[CliCase]:
    T = "commands"
    ws = lambda s, name: str(s.files / name)  # noqa: E731
    out = [
        CliCase(T, "help", P("-h")), CliCase(T, "help-long", P("--help")), CliCase(T, "help-full", P("--help-full")),
        # stock agents name models this home has no login for: verify reports them and exits 1
        CliCase(T, "verify", P("--verify"), exits=(0, 1)), CliCase(T, "verify-agent", P("--verify", WORKER)),
        CliCase(T, "bench", P("bench", "jsmark-bench"), contains="jsmark-answer", copy_home=True),
        CliCase(T, "login-list", P("auth", "login"), exits=(0, 1, 2), copy_home=True),
        CliCase(T, "logout", P("auth", "logout", "openai"), exits=(0, 1, 2), copy_home=True),
        CliCase(T, "models-edit", P("auth", "models", "openai"), exits=(0, 1, 2), copy_home=True),
        # js auth login from flags alone, the endpoint never contacted
        CliCase(T, "auth-login", P("auth", "login", "jsmark-box", "--api", "openai-completions",
                                   "--base-url", "http://127.0.0.1:9/v1", "--api-key", "jsmark-key",
                                   "--add-model", "m1", "--offline", "--non-interactive", "--json"),
                contains="jsmark-box", copy_home=True),
        CliCase(T, "auth-help", P("auth", "login", "-h"), contains="--api-key-env"),
        CliCase(T, "auth-help-long", P("auth", "login", "--help"), contains="--api-key-env"),
        # --test sends 1+1= to a port nothing listens on: the login and default are saved, the exit is 1
        CliCase(T, "auth-default-test", P("auth", "login", "jsmark-box", "--api", "openai-completions",
                                          "--base-url", "http://127.0.0.1:9/v1", "--api-key", "jsmark-key",
                                          "--add-model", "m1", "--default-model", "m1", "--all-models", "--test",
                                          "--non-interactive"), exits=(1,), copy_home=True),
        CliCase(T, "auth-login-env", P("auth", "login", "jsmark-box", "--provider", "deepseek",
                                       "--base-url", "http://127.0.0.1:9/v1", "--api-key-env", "JSMARK_KEY",
                                       "--header", "X-Jsmark=1", "--add-model", "m1", "--remove-model", "m1",
                                       "--offline", "--non-interactive", "--json"),
                contains="jsmark-box", copy_home=True, env={"JSMARK_KEY": "jsmark-key"}),
        CliCase(T, "refresh-model-catalog", P("--refresh-model-catalog"), exits=(0, 1), copy_home=True),
        CliCase(T, "compact", P("--compact", "jsmark-standard"), copy_home=True, exits=(0,)),
        CliCase(T, "acp", P("acp"), stdin=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                         "params": {"protocolVersion": 1}}) + "\n", exits=(0, 1)),
        CliCase(T, "commit", P("commit"), cwd="repo", exits=(0, 1, 2),
                prepare=lambda s, slot, home, cwd: _dirty_repo(cwd)),
        CliCase(T, "commit-target", lambda s, slot, home: ["commit", str(slot.fresh("commit-target"))], exits=(0, 1, 2)),
    ]
    # js init
    out += [
        # with --home, js init is the home's: a project init names the home by JS_HOME
        CliCase(T, "init-project", P("init"), cwd="scratch", named_home=False),
        CliCase(T, "init-project-full", P("init", "--full"), cwd="scratch", named_home=False),
        CliCase(T, "init-home", P("init"), cwd="home", copy_home=True),
        CliCase(T, "init-home-backup", P("init", "-b"), cwd="home", copy_home=True),
        CliCase(T, "init-home-backup-long", P("init", "--backup"), cwd="home", copy_home=True),
        CliCase(T, "init-home-archive", lambda s, slot, home: ["init", "-a", str(_made(slot.fresh("archive")))], cwd="home",
                copy_home=True),
        CliCase(T, "init-home-archive-long", lambda s, slot, home: ["init", "--archive"], cwd="home", copy_home=True),
        CliCase(T, "init-agent", lambda s, slot, home: ["agents", "new", f"jsmark-new-{slot.tag}",
                                                        "--kind", "subagent", "--description", "a new agent"],
                cwd="scratch", prepare=lambda s, slot, home, cwd: slot.fresh("noop")),
        CliCase(T, "init-help", P("init", "--help")),
        CliCase(T, "init-agent-help", P("agents", "new", "--help")),
        CliCase(T, "init-agent-help-short", P("agents", "new", "-h")),
    ]
    if not jsapi.commands_were_flags():
        out += [
            # auth login's flags on a login this home does not have: refused, nothing sent
            CliCase(T, "auth-models-flags", P("auth", "models", "jsmark-box", "--api", "openai-completions",
                                              "--base-url", "http://127.0.0.1:9/v1", "--api-key", "jsmark-key",
                                              "--default-model", "m1", "--all-models", "--test",
                                              "--non-interactive"), exits=(1, 2), copy_home=True),
            CliCase(T, "auth-models-env", P("auth", "models", "jsmark-box", "--provider", "deepseek",
                                            "--api-key-env", "JSMARK_KEY", "--header", "X-Jsmark=1",
                                            "--add-model", "m1", "--remove-model", "m1", "--offline",
                                            "--non-interactive", "--json"),
                    exits=(1, 2), copy_home=True, env={"JSMARK_KEY": "jsmark-key"}),
            CliCase(T, "logout-json", P("auth", "logout", "openai", "--json"), exits=(0, 1), copy_home=True),
            *(CliCase(T, f"auth-{word}-help", P("auth", word, "--help")) for word in ("logout", "list", "models")),
            CliCase(T, "providers-help", P("providers", "--help")),
            CliCase(T, "bench-session-none", P("bench", "jsmark-bench", "-s", "zz-no-such-run"), exits=(2,)),
            CliCase(T, "bench-session-none-long", P("bench", "jsmark-bench", "--session", "zz-no-such-run"), exits=(2,)),
            *(CliCase(T, f"commit-context{name}", P("commit", prompt, "docs", session, "jsmark-commit"), cwd="repo",
                      exits=(0, 1, 2), prepare=lambda s, slot, home, cwd: _dirty_repo(cwd))
              for name, prompt, session in (("", "-p", "-s"), ("-long", "--prompt", "--session"))),
            *(CliCase(T, f"{word}-help", P(word, "--help")) for word in ("bench", "commit", "acp")),
            CliCase(T, "help-command", P("help")),
            CliCase(T, "help-setting", P("help", "set", "MODEL"), contains="MODEL"),
            CliCase(T, "help-help", P("help", "--help")),
        ]
    out += new_agent_cases()
    out += demo_cases()
    # js rotate
    out += [
        CliCase(T, "rotate-dry-run", P("rotate", "--dry-run"), copy_home=True),
        CliCase(T, "rotate-age", P("rotate", "<1w", "--dry-run"), copy_home=True),
        CliCase(T, "rotate", P("rotate", "<1w"), copy_home=True),
        CliCase(T, "rotate-restore-list", P("rotate", "--restore"), copy_home=True, exits=(0, 1),
                prepare=lambda s, slot, home, cwd: _js(s, slot, home, ["rotate", "<1w"])),
        CliCase(T, "rotate-restore", P("rotate", "--restore", "jsmark-standard"), copy_home=True, exits=(0, 1),
                prepare=lambda s, slot, home, cwd: _js(s, slot, home, ["rotate", "<1w"])),
        CliCase(T, "rotate-extra", P("rotate", "--dry-run", "--extra", "ROTATE_AGE=1d"), copy_home=True, exits=(0, 2)),
        CliCase(T, "rotate-help", P("rotate", "--help")),
    ]
    # js board and js say: the log printed, and a message with no run to reach
    out += [
        CliCase(T, "board", P("board", "--no-follow")),
        CliCase(T, "board-which", P("board", "main", "--lines", "5", "--no-follow")),
        CliCase(T, "board-which-short", P("board", "main", "-n", "5", "--no-follow")),
        CliCase(T, "board-help", P("board", "--help")),
        CliCase(T, "say", P("say", "jsmark message"), exits=(0, 1)),
        CliCase(T, "say-target", P("say", "--room", "jsmark", "t1.1", "jsmark message"), exits=(0, 1)),
        CliCase(T, "say-help", P("say", "--help")),
    ]
    # js completions: the script of each shell
    out += [
        *(CliCase(T, f"completions-{shell}", P("completions", shell), contains="providers")
          for shell in ("bash", "zsh", "fish")),
        CliCase(T, "completions-help", P("completions", "--help")),
        CliCase(T, "completions-unknown-shell", P("completions", "tcsh"), exits=(2,)),
    ]
    # js cleanup: dry runs over a scratch tree, and one real run without a model
    out += [
        CliCase(T, "cleanup-dry-run", lambda s, slot, home: ["cleanup", "--dry-run", "--no-model",
                                                             str(_scratch_tree(slot))], exits=(0, 1)),
        CliCase(T, "cleanup-no-model", lambda s, slot, home: ["cleanup", "--no-model", str(_scratch_tree(slot))],
                exits=(0, 1)),
        CliCase(T, "cleanup-model", lambda s, slot, home: ["cleanup", "--dry-run", "-m", "fake", "-r", "low",
                                                           str(_scratch_tree(slot))], exits=(0, 1)),
        CliCase(T, "cleanup-model-long", lambda s, slot, home: ["cleanup", "--dry-run", "--model", "fake",
                                                                "--reasoning", "low", str(_scratch_tree(slot))],
                exits=(0, 1)),
        CliCase(T, "cleanup-help", P("cleanup", "--help")),
    ]
    # js schedule, against stand-in systemctl and crontab
    out += [
        CliCase(T, "schedule-list", P("schedule"), exits=(0, 1)),
        CliCase(T, "schedule-rotate", P("schedule", "rotate", "--at", "03:30"), exits=(0, 1), copy_home=True),
        CliCase(T, "schedule-remove", P("schedule", "rotate", "--remove"), exits=(0, 1), copy_home=True),
        CliCase(T, "schedule-cleanup", P("schedule", "cleanup", "--allow-unattended-cleanup"), exits=(0, 1),
                copy_home=True),
        CliCase(T, "schedule-bump-deps", P("schedule", "bump-deps", "--at", "02:30"), exits=(0, 1), copy_home=True),
        CliCase(T, "schedule-help", P("schedule", "--help")),
    ]
    # js bump-deps: never on a real checkout. A directory that is none fails
    # before anything runs, and its line goes to a file in the copied home.
    out += [
        CliCase(T, "bump-deps-not-a-checkout", lambda s, slot, home: [
            "bump-deps", "--dry-run", "--repo", str(home / "no-checkout"),
            "--extra", f"BUMP_DEPS_THREADS_FILE={home / 'threads.md'}"], exits=(1,), copy_home=True),
        CliCase(T, "bump-deps-help", P("bump-deps", "--help")),
    ]
    # js expand: every option
    out += [
        CliCase(T, "expand", P("expand")),
        CliCase(T, "expand-file", lambda s, slot, home: ["expand", ws(s, "pages.md")]),
        CliCase(T, "expand-stdin", P("expand", "-"), stdin="jsmark !{sh echo expanded} %%CURRENT_PROJECT%%\n",
                contains="expanded"),
        CliCase(T, "expand-agent", P("expand", "-a", "jsmark-messages", "--messages"), contains="fabricated answer"),
        CliCase(T, "expand-agent-long", P("expand", "--agent", WORKER), contains="jsmark worker agent"),
        CliCase(T, "expand-model", P("expand", "-m", "fake")), CliCase(T, "expand-model-long", P("expand", "--model", "fake")),
        CliCase(T, "expand-cd", lambda s, slot, home: ["expand", "-C", str(s.project / "sub")]),
        CliCase(T, "expand-session", P("expand", "-s", "jsmark-standard")),
        CliCase(T, "expand-session-long", P("expand", "--session", "jsmark-standard")),
        CliCase(T, "expand-prompt", P("expand", "-a", "jsmark-messages", "--messages", "-p", "the prompt"),
                contains="the prompt"),
        CliCase(T, "expand-prompt-long", P("expand", "--prompt", "the prompt", "--messages")),
        CliCase(T, "expand-mode", P("expand", "--mode", "repl")),
        CliCase(T, "expand-mode-headless", P("expand", "--mode", "headless")),
        CliCase(T, "expand-trace", P("expand", "--trace")), CliCase(T, "expand-json", P("expand", "--json")),
        CliCase(T, "expand-system-prompt-file", lambda s, slot, home: ["expand", "--system-prompt-file",
                                                                       ws(s, "pages.md")]),
        CliCase(T, "expand-system-prompt", P("expand", "--system-prompt", "jsmark system")),
        CliCase(T, "expand-you-are", P("expand", "--you-are", "a helper")),
        CliCase(T, "expand-append", P("expand", "--append-system-prompt", "more")),
        CliCase(T, "expand-no-env", P("expand", "--no-env")), CliCase(T, "expand-chat", P("expand", "--chat")),
        CliCase(T, "expand-no-agents-md", P("expand", "--no-agents-md")), CliCase(T, "expand-bare", P("expand", "--bare")),
        CliCase(T, "expand-tools", P("expand", "--tools", "read")), CliCase(T, "expand-no-tools", P("expand", "--no-tools")),
        CliCase(T, "expand-code-off", P("expand", "--im-a-pussy")),
        CliCase(T, "expand-no-shell-history", P("expand", "-i")),
        CliCase(T, "expand-no-shell-history-long", P("expand", "--no-shell-history")),
        CliCase(T, "expand-extra", P("expand", "--extra", "INLINE_CODE=off")),
        CliCase(T, "expand-preset", P("expand", "--preset", "jsmark")),
        CliCase(T, "expand-no-local-config", P("expand", "--no-local-config")),
        CliCase(T, "expand-no-global-config", P("expand", "--no-global-config")),
        CliCase(T, "expand-isolate", P("expand", "--isolate")), CliCase(T, "expand-no-isolate", P("expand", "--no-isolate")),
        CliCase(T, "expand-help", P("expand", "--help")),
        CliCase(T, "expand-missing-file", P("expand", "/no/such/jsmark.md"), exits=(2,)),
    ]
    out += generate_cases()
    return out


def new_agent_cases() -> list[CliCase]:
    prompt = "Review the benchmark output."
    expected = {"tools": ["shell:eager", "read:lazy"], "model": "fake", "secondary_model": "fake-small",
                "reasoning": "low", "max_tokens": 512}
    # -t writes its entries as typed: a bare name is `:eager` in the grammar.
    typed = {**expected, "tools": ["shell", "read:lazy"]}

    def checker(wanted: dict) -> Callable[[Path, list[str]], str]:
        def check(home: Path, words: list[str]) -> str:
            import yaml

            agent = home / "etc" / "agents" / words[-1]
            manifest = yaml.safe_load((agent / "agent.yaml").read_text())
            wrong = {key: manifest.get(key) for key, value in wanted.items() if manifest.get(key) != value}
            if wrong:
                return f"the scaffolded manifest does not match the requested values: {wrong}"
            return "" if (agent / "01-prompt.md").read_text() == prompt + "\n" else "the scaffolded prompt differs"
        return check

    def make(name: str, *options: str) -> CliCase:
        return CliCase("commands", f"init-agent-{name}",
                       lambda s, slot, home: ["agents", "new", *options, f"jsmark-{name}-{slot.tag}"],
                       cwd="scratch", check_files=checker(expected if "json" in name else typed))

    order = json.dumps({**expected, "prompt": prompt})
    return [
        make("short-flags", "-t", "shell,read:lazy", "-m", "fake", "-r", "low", "-p", prompt,
             "--secondary-model", "fake-small", "--max-tokens", "512"),
        make("long-flags", "--tools", "shell,read:lazy", "--model", "fake", "--reasoning", "low", "--prompt", prompt,
             "--secondary-model", "fake-small", "--max-tokens", "512"),
        make("short-json", "-j", order),
        make("long-json", "--json", order),
    ]


def demo_cases() -> list[CliCase]:
    from js.commands import COMMANDS

    if "demo" not in COMMANDS:
        return []
    def check(home: Path, words: list[str]) -> str:
        text = Path(words[-1]).read_text()
        return "" if "conversation" in text and "\x1b[" in text else "the demo file lacks the rendered group or ANSI"

    return [
        CliCase("commands", "demo-all", P("demo"), contains="━━ colors ━━", sample_traceback=True),
        CliCase("commands", "demo-stdout", P("demo", "conversation", "-o", "-", "--width", "100",
                                             "--theme", "paper", "--extra", "SHELL_LIVE_LINES_MAX=4"),
                check=lambda text: "" if "conversation" in text and "\x1b[" in text else "the demo lacks ANSI"),
        CliCase("commands", "demo-output", lambda s, slot, home: [
            "demo", "conversation", "--output", str(slot.fresh("demo.ansi"))], check_files=check),
        CliCase("commands", "demo-help", P("demo", "--help")),
        CliCase("commands", "demo-unknown-group", P("demo", "jsmark-no-group"), exits=(2,)),
    ]


def generate_cases() -> list[CliCase]:
    """`js generate --dry-run`: every operation, and every option with an
    operation it applies to (generate_cli's own table of which is which)."""
    from js import generate_cli

    parser, allowed = generate_cli.parser()
    T = "commands"
    out = [CliCase(T, "generate-help", P("generate", "--help")),
           CliCase(T, "generate-long-names", P("generate", "--t2i", "--dry-run", "--prompt", "jsmark picture",
                                               "--model", "fake"), exits=(0, 1, 2))]
    files = {"image": "image.png", "ref": "image.png", "mask": "image.png", "markup": "image.png",
             "first_frame": "image.png", "last_frame": "image.png", "video": "data.bin", "audio_file": "data.bin",
             "composition_plan": "pages.md", "prompt_file": "pages.md"}
    values = {"count": "2", "duration": "4", "size": "1024x1024", "quality": "high", "background": "opaque",
              "aspect_ratio": "16:9", "resolution": "720p", "keyframe": "1=FILE", "resume": "job-1",
              "voice": "alloy", "instructions": "calm", "language": "en", "lyrics": "la la",
              "param_json": 'seed=7', "space": "user/space", "api_name": "/predict", "format": "png",
              "model": "fake", "url": "http://127.0.0.1:9/v1", "enhance_model": "fake", "agent": "media-writer",
              "enhance_url": "http://127.0.0.1:9/v1", "output": "OUT"}
    ops = list(generate_cli.KINDS)

    def line(op: str, extra: list[str]) -> Callable:
        def argv(s, slot, home):
            words = ["generate", f"--{op}", "--dry-run", "-p", "jsmark picture", "-m", "fake"]
            out_dir = slot.fresh("generated")
            for word in extra:
                if word == "FILE":
                    word = str(s.files / "image.png")
                words.append(word.replace("OUT", str(out_dir)).replace("=FILE", "=" + str(s.files / "image.png")))
            return words
        return argv

    for op in ops:
        out.append(CliCase(T, f"generate-{op}", line(op, []), exits=(0, 1, 2)))
    for action in parser._actions:
        if not action.option_strings or action.dest in ("help", "op", "dry_run", "prompt"):
            continue
        op = sorted(allowed.get(action.dest) or {"t2i"})[0]
        for flag in action.option_strings:
            if flag in ("-p", "--prompt", "-m", "--model"):
                continue
            nargs0 = action.nargs == 0 or type(action).__name__ in ("_StoreTrueAction", "BooleanOptionalAction")
            if nargs0:
                extra = [flag]
            elif action.dest in files:
                extra = [flag, "FILE" if action.dest != "keyframe" else "1=FILE"]
            else:
                extra = [flag, values.get(action.dest, "jsmark")]
            out.append(CliCase(T, f"generate-{slug(flag)}", line(op, extra), exits=(0, 1, 2)))
    return out


def start_cases() -> list[CliCase]:
    return [
        CliCase("start", "repl-empty-home", P(), home="empty", pty=True),
        CliCase("start", "repl-full-home", P(), pty=True),
        CliCase("start", "repl-new-session", lambda s, slot, home: ["-s", f"jsmark-fresh-{slot.tag}"],
                pty=True, prepare=lambda s, slot, home, cwd: slot.fresh("noop")),
    ]


def resume_cases() -> list[CliCase]:
    T = "resume"

    def latest(s, slot, home, cwd):
        # The standard chat becomes the one --last opens. Up to 32d4e45a js kept its path in a file.
        script = ("import sys\nfrom pathlib import Path\nfrom js import memory, paths, session_catalog, session_store\n"
                  "paths.configure_home(sys.argv[1])\nchat = Path(sys.argv[2])\n"
                  "if hasattr(session_store, 'write_latest'):\n"
                  "    session_store.write_latest(paths.agent_cache_dir('defaultagent'), chat)\n"
                  "else:\n"
                  "    session_catalog.record_session_start(chat, cwd=Path.cwd(), agent='defaultagent', mode='repl', by_hand=True)\n"
                  "    memory.append_message(chat, {'role': 'user', 'content': 'jsmark typed'})\n")
        subprocess.run([s.bench.python, "-c", script, str(home), str(_chat_path(s, home, "jsmark-standard"))],
                       env=_env(s, slot, home), check=True, capture_output=True)

    standard = messages_between(200, 2000)
    # The deep chat is past the scripted model's context, so a resume compacts
    # it and sends the summary and what is kept: more than a new chat's two.
    deep = messages_between(100, 10 ** 9)

    return [
        CliCase(T, "standard-by-name", P("-s", "jsmark-standard", "-p", "jsmark again"), check=standard, copy_home=True),
        CliCase(T, "deep-by-name", P("-s", "jsmark-deep", "-p", "jsmark again"), check=deep, timeout=DEEP_TIMEOUT_S, copy_home=True),
        CliCase(T, "standard-by-name-long", P("--session", "jsmark-standard", "-p", "x"), check=standard, copy_home=True),
        CliCase(T, "standard-by-key", P("--session-key", "jsmark-key-standard", "-p", "x"), check=standard, copy_home=True),
        CliCase(T, "standard-last", P("--last", "-p", "x"), check=standard, copy_home=True, prepare=latest),
        CliCase(T, "standard-last-prompt", P("-lp", "x"), check=standard, copy_home=True, prepare=latest),
        CliCase(T, "picker-without-terminal", P("-s"), exits=(0, 1, 2)),
    ]


def session_cases() -> list[CliCase]:
    T = "sessions"
    return [
        CliCase(T, "save-new", lambda s, slot, home: ["-s", f"jsmark-saved-{slot.tag}", "-p", "x"],
                contains="jsmark-answer", prepare=lambda s, slot, home, cwd: slot.fresh("noop")),
        CliCase(T, "save-generated-name", run_prompt(), contains="jsmark-answer"),
        CliCase(T, "list", P("sessions", "--json"), contains="jsmark-deep"),
        CliCase(T, "list-many", P("sessions", "--json"), contains="jsmark-many-49"),
        CliCase(T, "compact-standard", P("--compact", "jsmark-standard"), copy_home=True),
        CliCase(T, "compact-deep", P("--compact", "jsmark-deep"), copy_home=True),
    ]


# What a command of today was up to 9d9fe389: a flag, or another command. The longest that fits a line is its.
ONCE = {("agents", "new"): ("init", "agent"), ("agents",): ("--list-agents",), ("models",): ("--list-models",),
        ("sessions",): ("--list-sessions",), ("providers",): ("--list-providers",), ("auth", "list"): ("--list-logins",),
        ("auth", "logout"): ("--logout",), ("auth", "models"): ("--models-edit",), ("bench",): ("--bench",),
        ("commit",): ("--commit",), ("acp",): ("--acp",)}


def _once(words: list[str]) -> list[str]:
    if words == ["auth", "login"]:                 # with a login's name it was a command already
        return ["--login"]
    for size in (2, 1):
        if tuple(words[:size]) in ONCE:
            return [*ONCE[tuple(words[:size])], *words[size:]]
    return words


def all_cases(setup_values: dict | None = None) -> list[CliCase]:
    cases = (print_cases(setup_values or {}) + json_cases() + listing_cases() + command_cases() + start_cases()
             + resume_cases() + session_cases())
    if jsapi.commands_were_flags():
        for case in cases:
            case.argv = lambda s, slot, home, today=case.argv: _once(today(s, slot, home))
    return cases


# ------------------------------------------------------------------ preparing

def _made(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _dirty_repo(path: Path) -> None:
    (path / f"change-{time.monotonic_ns()}.txt").write_text("a change to commit\n")


def _scratch_tree(slot: Slot) -> Path:
    root = slot.fresh("cleanup-tree")
    for n in range(30):
        (root / f"dir{n % 5}").mkdir(parents=True, exist_ok=True)
        (root / f"dir{n % 5}" / f"old{n}.log").write_text("x\n" * 50)
    return root


def _chat_path(s: Setup, home: Path, name: str) -> Path:
    slug_ = str(s.project.resolve()).replace("/", "-").replace("_", "-")
    return home / "var" / "sessions" / slug_ / name / "session.jsonl"


def _js(s: Setup, slot: Slot, home: Path, words: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([s.bench.python, "-m", "jsmark.launch", "--home", str(home), *words],
                          env=_env(s, slot, home), cwd=str(cwd or s.project), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=300, check=False)


def _env(s: Setup, slot: Slot, home: Path) -> dict:
    env = homes.child_env(s.bench.js_root, home, s.user, slot.port, {
        "JSMARK_MODELS_DEV": str(s.models_dev), "JSMARK_STUB_LOG": str(slot.root / "stubs.log"),
        "PATH": f"{s.stubs}:{os.environ.get('PATH', '/usr/bin')}"})
    if "http_port" in s.bench.services:
        env["JSMARK_HTTP_PORT"] = str(s.bench.services["http_port"])
    return profiles.scope_env(env) if profiles.limits(s.bench.profile) else env


def prepare(bench, root: Path) -> Setup:
    """The template homes, the project, the files and the stand-ins, once a run."""
    root.mkdir(parents=True, exist_ok=True)
    files = data.workspace(root / "files")
    user = homes.user_home(root / "user")
    project = root / "project"
    (project / "sub").mkdir(parents=True, exist_ok=True)
    if not (project / ".git").exists():
        subprocess.run(["git", "init", "-q", str(project)], check=True, env={**os.environ, "HOME": str(user), "XDG_CONFIG_HOME": str(user / ".config")})
    repo = root / "repo"
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env={**os.environ, "HOME": str(user), "XDG_CONFIG_HOME": str(user / ".config")})
    stubs = root / "stubs"
    stubs.mkdir(exist_ok=True)
    for name, body in (("systemctl", "exit 0"), ("crontab", '[ "$1" = "-l" ] && exit 1; cat >/dev/null; exit 0')):
        path = stubs / name
        path.write_text(STUB.format(body=body))
        path.chmod(0o755)
    models_dev = root / "models-dev.json"
    models_dev.write_text(json.dumps(MODELS_DEV))
    empty = homes.make_home(root / "home-empty")
    full = homes.make_home(root / "home-full")
    (full / "jsrc.jsmark").write_text("set SHELL_LIVE_LINES_MAX 4\n")
    setup = Setup(bench, root, full, empty, user, project, repo, files, stubs, models_dev)
    env = homes.child_env(bench.js_root, full, user)
    for which in ("standard", "deep"):
        chat.install(bench.python, env, full, project, f"jsmark-{which}", which)
    for n in range(50):
        path = _chat_path(setup, full, f"jsmark-many-{n}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_chat_path(setup, full, "jsmark-standard").read_bytes()[:20000].rsplit(b"\n", 1)[0] + b"\n")
    # agents the commands name, written as the Prompt Mark writes them
    agents = full / "etc" / "agents"
    for name, files_ in {"jsmark-bench": {"01-prompt.md": "jsmark benchmark agent\n",
                                          "agent.yaml": "description: benchmarks.\nkind: benchmark\ntools:\n  - read:eager\n",
                                          "02-benchmark.md": "jsmark benchmark one\n",
                                          "03-benchmark.md": "jsmark benchmark two\n"},
                         WORKER: {"01-prompt.md": "jsmark worker agent\n",
                                  "agent.yaml": "description: JS Mark's worker.\nkind: subagent\ntools:\n  - read:eager\n"},
                         "jsmark-messages": {"01-prompt.md": "jsmark messages agent\n",
                                             "agent.yaml": "description: messages.\nkind: subagent\ntools:\n  - read:eager\n",
                                             "02-user.md": "jsmark first user turn %%PROMPT%%\n",
                                             "02-agent.md": "jsmark fabricated answer\n"}}.items():
        for file, text in files_.items():
            (agents / name).mkdir(parents=True, exist_ok=True)
            (agents / name / file).write_text(text)
    # the session-key chat: made by js, then given the standard chat
    slot = Slot(0, bench.services.get("model_port", 0), root / "prep.jsonl", root / "prep")
    done = _js(setup, slot, full, ["--session-key", "jsmark-key-standard", "-p", "make"])
    # the chat the key names, from the Continue line's --session NAME
    words = done.stderr.split()
    if done.returncode != 0 or "--session" not in words:
        raise RuntimeError(f"could not make the --session-key chat: {done.stderr[-500:]}")
    name = words[words.index("--session") + 1]
    shutil.copyfile(_chat_path(setup, full, "jsmark-standard"), _chat_path(setup, full, name))
    for template in (full, empty):
        pristine = _pristine(template)
        if pristine.exists():
            shutil.rmtree(pristine)
        shutil.copytree(template, pristine, symlinks=True)
    return setup


# ------------------------------------------------------------------ running

def _pristine(template: Path) -> Path:
    return template.with_name(template.name + "-pristine")


def _home_for(s: Setup, case: CliCase, slot: Slot) -> Path:
    template = {"full": s.full, "empty": s.empty}[case.home]
    if not case.copy_home:
        return template
    copy = slot.fresh("home")
    # from the copy no case runs in, so nothing writes it while it is copied
    shutil.copytree(_pristine(template), copy, symlinks=True)
    return copy


def _cwd_for(s: Setup, case: CliCase, slot: Slot, home: Path) -> Path:
    if case.cwd == "project":
        return s.project
    if case.cwd == "files":
        return s.files
    if case.cwd == "home":
        return home
    if case.cwd == "repo":
        return s.repo
    path = slot.fresh("scratch")
    path.mkdir(parents=True)
    return path


def _sample(s: Setup, case: CliCase, slot: Slot) -> tuple[float, str]:
    home = _home_for(s, case, slot)
    cwd = _cwd_for(s, case, slot, home)
    if case.prepare:
        case.prepare(s, slot, home, cwd)
    words = case.argv(s, slot, home)
    argv = [s.bench.python, "-m", "jsmark.launch", *(["--home", str(home)] if case.named_home else []), *words]
    env = {**_env(s, slot, home), **case.env}
    if case.pty:
        return _sample_pty(s, case, argv, env, cwd, slot)
    with counters.Counter(started=True) if s.bench.counting else contextlib.nullcontext() as counter:
        started = time.monotonic_ns()
        done = subprocess.run(s.bench.scoped(argv), env=env, cwd=str(cwd), input=case.stdin, capture_output=True,
                              text=True, timeout=case.timeout, check=False,
                              stdin=None if case.stdin is not None else subprocess.DEVNULL)
        ended = time.monotonic_ns()
        if counter:
            slot.cost = counter.read()
    model_ns = model_mod.union_ns(model_mod.model_intervals(slot.log, started, ended))
    ms = (ended - started - model_ns) / 1e6
    both = done.stdout + done.stderr
    crash_output = done.stderr if case.sample_traceback else both
    if TRACEBACK in crash_output:
        return ms, "crashed: " + crash_output[crash_output.index(TRACEBACK):][:300]
    if done.returncode not in case.exits:
        return ms, f"exit {done.returncode}, not {'/'.join(map(str, case.exits))}: {both.strip()[-300:]!r}"
    if case.contains and case.contains not in done.stdout:
        return ms, f"stdout lacks {case.contains!r}: {done.stdout[-200:]!r}"
    if case.check is not None and (fault := case.check(done.stdout)):
        return ms, fault
    if case.check_files is not None:
        return ms, case.check_files(home, words)
    return ms, ""


def _sample_pty(s: Setup, case: CliCase, argv: list[str], env: dict, cwd: Path, slot: Slot) -> tuple[float, str]:
    from ..terminal import PtyTerminal

    term = PtyTerminal(counting=s.bench.counting)
    profile = s.bench.profile
    started = term.start(s.bench.scoped(argv), env=env, cwd=cwd, cols=profile.cols, rows=profile.rows)
    try:
        seen = term.wait(lambda screen: screen.cursor_line().startswith("❯") and "ctx" in screen.lines[screen.cursor[1] - 1],
                         since=started, timeout=case.timeout)
        if seen.effect is None:
            return 0.0, "no first prompt: " + term.screen.text()[-300:]
        if term.counter:
            slot.cost = term.counter.settled(term.quiet)
        model_ns = model_mod.union_ns(model_mod.model_intervals(slot.log, started, seen.effect))
        return (seen.effect - started - model_ns) / 1e6, ""
    finally:
        term.close(2.0)


def start_models(count: int, root: Path, profile) -> list[Slot]:
    pin = ["taskset", "-c", ",".join(map(str, profiles.bench_cores(profile)))] if profile.cores else []
    here = Path(__file__).resolve().parents[2]
    slots = []
    for index in range(count):
        log = root / f"slot{index}" / "model.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([*pin, sys.executable, "-m", "jsmark.model", "--log", str(log)], stdout=subprocess.PIPE,
                                text=True, env={**os.environ, "PYTHONPATH": str(here)})
        slots.append(Slot(index, int(proc.stdout.readline()), log, root / f"slot{index}", proc))
    return slots


def selected(bench) -> list[CliCase]:
    return [c for c in all_cases() if matches(f"cli.{c.test}", bench.tests) or matches(c.id, bench.tests)]


def run(bench, run_index: int) -> list[score.CaseRun]:
    root = bench.work_root / "cli"
    setup = prepare(bench, root / "prepared") if "cli_setup" not in bench.services else bench.services["cli_setup"]
    bench.services["cli_setup"] = setup
    width = 1 if profiles.limits(bench.profile) else CLI_SLOTS
    slots = start_models(width, root / f"run{run_index}", bench.profile)
    free = list(slots)
    lock = threading.Lock()
    cases = selected(bench)

    def one(case: CliCase) -> score.CaseRun:
        with lock:
            slot = free.pop()
        try:
            samples, wrong = [], ""
            # the deep chat once: it is minutes of 0d9fbf24
            for _ in range(case_mod.COUNTED_SAMPLES if bench.counting and case.timeout < DEEP_TIMEOUT_S else case.samples):
                try:
                    ms, wrong = _sample(setup, case, slot)
                except subprocess.TimeoutExpired:
                    ms, wrong = 0.0, f"did not finish in {case.timeout:.0f}s"
                if wrong:
                    break
                samples.append(ms)
                if bench.counting:
                    bench.counts.append(counters.row(case.id, ms, (0, 0), slot.cost))
            wrong = results.anonymous(wrong)
            bench.log.event("result", cell="cli", action=case.id, run=run_index, n=len(samples),
                            time_ms=score.case_time(samples) if samples else None, wrong=wrong)
            return score.CaseRun(case.id, f"cli.{case.test}", samples, wrong)
        finally:
            with lock:
                free.append(slot)

    try:
        with ThreadPoolExecutor(max_workers=width) as pool:
            return list(pool.map(one, cases))
    finally:
        for slot in slots:
            if slot.proc is not None:
                slot.proc.terminate()
                slot.proc.wait()           # its CPU time is then this process's (`load.Meter`)


def listing(bench) -> dict:
    """The options js has and the words each case's command line names."""
    import importlib

    from js import command_line, commands, generate_cli

    options: dict[str, list[str]] = {"js": [s for a in command_line.parser()._actions for s in a.option_strings]}
    borrowed = {(*a.option_strings, a.help) for a in command_line.parser()._actions}
    names = [name for name, command in commands.COMMANDS.items() if command.in_shell]
    for name in names:
        mod = importlib.import_module(f"js.{commands.COMMANDS[name].shell}")
        made = mod.parser()
        parser = made[0] if isinstance(made, tuple) else made
        # An option js has too (`command_line.borrow`) is covered by js's cases.
        options[name] = [s for a in parser._actions if (*a.option_strings, a.help) not in borrowed
                         for s in a.option_strings] + [
            f"<{a.dest}>" for a in parser._actions if not a.option_strings]
        for word, sub in getattr(mod, "subcommands", dict)().items():
            options[f"{name} {word}"] = [s for a in sub._actions for s in a.option_strings]
    _ = generate_cli
    fake_setup = Setup(bench, Path("/S"), Path("/S/full"), Path("/S/empty"), Path("/S/user"),
                       Path("/S/project"), Path("/S/repo"), Path("/S/files"), Path("/S/stubs"), Path("/S/m.json"))
    cases = []
    with tempfile.TemporaryDirectory(prefix="jsmark-listing-") as work:
        fake_slot = Slot(0, 1, Path("/S/log"), Path(work))
        for case in all_cases():
            words = case.argv(fake_setup, fake_slot, Path("/S/home"))
            cases.append({"id": case.id, "test": f"cli.{case.test}", "covers": {"argv": words}})
    # every case's command line starts `--home DIR` (`_sample`)
    return {"options": options, "commands": names, "cases": cases, "always": ["--home"]}


def gaps(found: dict) -> list[str]:
    """Each option string and positional of js and of every js command that
    no case's command line names."""
    out = []
    lines = [c["covers"]["argv"] for c in found["cases"]]
    for command in ["js", *found["commands"], *[k for k in found["options"] if " " in k]]:
        if command == "js":
            mine = [w for w in lines if not w or w[0] not in found["commands"]]
        else:
            words = command.split()
            mine = [w[len(words):] for w in lines if w[:len(words)] == words]
            if not mine:
                out.append(f"command {command}: no case")
                continue
        for option in found["options"].get(command, []):
            if option in found.get("always", []):
                continue
            if option.startswith("<"):
                if not any(any(not x.startswith("-") for x in w) for w in mine):
                    out.append(f"{command} {option}: no case")
                continue
            if option in ("-h", "--help") and command != "js":
                if not any(option in w or "--help" in w for w in mine):
                    out.append(f"{command} {option}: no case")
                continue
            if not any(option in w or any(x.startswith(option + "=") for x in w) for w in mine):
                out.append(f"{command} {option}: no case")
    return out
