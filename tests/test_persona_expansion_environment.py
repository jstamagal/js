"""Derived agent expansion variables belong to its child environment only."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from js import persona, promptexpand, secret_patterns


@pytest.mark.parametrize("existing", [False, True])
def test_agent_expansion_keeps_ambient_environment_unchanged(monkeypatch, existing):
    names = ("JS_ROOT", "JS_SHELL", secret_patterns.ENV_VAR)
    for name in names:
        if existing:
            monkeypatch.setenv(name, "ambient-" + name)
        else:
            monkeypatch.delenv(name, raising=False)
    before = dict(os.environ)
    cfg = SimpleNamespace(allow_inline_code=True, settings={"SHELL_PROGRAM": "/bin/sh"})
    expected = str(Path(persona.__file__).resolve().parents[1]) + "|/bin/sh"
    result = persona.expand_agent_text(
        "{{JS_ROOT}}|!{env JS_SHELL}\n!{sh printf '%s|%s' \"$JS_ROOT\" \"$JS_SHELL\"}", cfg,
    )
    assert result == expected + "\n" + expected
    assert dict(os.environ) == before


def test_explicit_code_environment_is_isolated_between_concurrent_expansions():
    barrier = threading.Barrier(2)
    def expand(value):
        barrier.wait(timeout=2)
        return promptexpand.expand_prompt("{{EXPANSION_SENTINEL}}|!{sh sleep 0.1; printf %s \"$EXPANSION_SENTINEL\"}",
                                          allow_code=True, env={**os.environ, "EXPANSION_SENTINEL": value})
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(expand, ["one", "two"])) == ["one|one", "two|two"]


def test_explicit_code_environment_resets_after_expansion_error(monkeypatch, capsys):
    monkeypatch.setenv("EXPANSION_SENTINEL", "ambient")
    private = {**os.environ, "EXPANSION_SENTINEL": "private"}
    assert promptexpand.expand_prompt("!{sh exit 3}", allow_code=True, env=private) == ""
    assert capsys.readouterr().err
    assert promptexpand.expand_prompt(
        "{{EXPANSION_SENTINEL}}|!{sh printf '%s' \"$EXPANSION_SENTINEL\"}", allow_code=True,
    ) == "ambient|ambient"
