"""JS Mark's completeness (bench/jsmark): every mark covers everything this
js can do, and a mark missing a case for something says so.

The listings come from `run.py --gaps --json`, which reads what js can do
from js itself (the tool registry, the keymap and command tables, the
parsers, the inline subsystems) in a home of the benchmark's own."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench" / "jsmark"
sys.path.insert(0, str(BENCH))

import run as jsmark_run  # noqa: E402


@pytest.fixture(scope="module")
def found(tmp_path_factory):
    work = tmp_path_factory.mktemp("jsmark-work")
    env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("JS_")}
    env["JSMARK_WORK"] = str(work)
    done = subprocess.run([sys.executable, str(BENCH / "run.py"), "--gaps", "--json"], capture_output=True,
                          text=True, env=env, cwd=str(ROOT), timeout=600, check=False)
    assert done.stdout.strip(), done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[0])


@pytest.mark.parametrize("mark", ["repl", "tool", "agent", "cli", "prompt"])
def test_every_mark_covers_everything_js_can_do(found, mark):
    assert found[mark]["gaps"] == []


def _without(listing: dict, keep) -> dict:
    out = copy.deepcopy(listing)
    out["cases"] = [c for c in out["cases"] if keep(c)]
    return out


def test_tool_mark_names_a_tool_with_no_test(found):
    listing = _without(found["tool"]["listing"], lambda c: c["test"] != "tool.read")
    gaps = jsmark_run.gaps("tool", listing)
    assert any("tool.read" in gap for gap in gaps)


def test_tool_mark_names_a_parameter_no_case_gives(found):
    listing = copy.deepcopy(found["tool"]["listing"])
    for case in listing["cases"]:
        case["covers"]["calls"] = [(name, [p for p in params if not (name == "read" and p == "start_byte")],
                                    {k: v for k, v in values.items() if not (name == "read" and k == "start_byte")})
                                   for name, params, values in case["covers"]["calls"]]
    read = next(t for t in listing["tools"] if t["name"] == "read")
    if "start_byte" not in read["params"]:
        pytest.skip("read has no start_byte parameter in this js")
    gaps = jsmark_run.gaps("tool", listing)
    assert any("read" in gap and "start_byte" in gap for gap in gaps)


def test_repl_mark_names_a_command_with_no_case(found):
    listing = _without(found["repl"]["listing"], lambda c: "stats" not in (c["covers"].get("command") or []))
    gaps = jsmark_run.gaps("repl", listing)
    assert any("stats" in gap for gap in gaps)


def test_repl_mark_names_a_key_action_with_no_case(found):
    listing = _without(found["repl"]["listing"], lambda c: "redraw" not in (c["covers"].get("action") or []))
    gaps = jsmark_run.gaps("repl", listing)
    assert any("redraw" in gap for gap in gaps)


def test_repl_mark_names_a_setting_help_has_no_case_for(found):
    key = next(iter(found["repl"]["listing"]["surface"]["settings"]))
    listing = _without(found["repl"]["listing"], lambda c: key not in (c["covers"].get("help_setting") or []))
    gaps = jsmark_run.gaps("repl", listing)
    assert any(key in gap for gap in gaps)


def test_repl_mark_names_a_new_command_js_gains(found):
    listing = copy.deepcopy(found["repl"]["listing"])
    listing["surface"]["commands"]["zz-new"] = "/zz-new"
    # Neither the command nor its /help has a case.
    gaps = jsmark_run.gaps("repl", listing)
    assert len([gap for gap in gaps if "zz-new" in gap]) >= 2


def test_cli_mark_names_an_option_no_case_gives(found):
    listing = copy.deepcopy(found["cli"]["listing"])
    listing["options"]["js"].append("--zz-new-flag")
    gaps = jsmark_run.gaps("cli", listing)
    assert any("--zz-new-flag" in gap for gap in gaps)


def test_agent_mark_names_a_width_with_no_case(found):
    listing = _without(found["agent"]["listing"], lambda c: c["covers"].get("width") != 32)
    gaps = jsmark_run.gaps("agent", listing)
    assert any("32" in gap for gap in gaps)


def test_prompt_mark_names_a_variable_with_no_case(found):
    name = found["prompt"]["listing"]["variables"][0]
    listing = _without(found["prompt"]["listing"], lambda c: c["covers"].get("variable") != name)
    gaps = jsmark_run.gaps("prompt", listing)
    assert any(name in gap for gap in gaps)
