"""Completeness: what a part of js can do that no case fires.

Each function takes a mark's listing (what the js under test can do, read
from js itself, and what each case exercises) and returns the gaps, one
line each. The completeness tests fail on any gap, so a tool, parameter,
value, key, command, op or flag added to js needs a case the day it lands.
"""

from __future__ import annotations


def tool_gaps(listing: dict) -> list[str]:
    """Tool Mark: every tool that is not Agent Mark's has a test; every
    parameter of it is given by a case; every enum value is given; every
    boolean is given its non-default value; every tool has a case whose call
    is refused or fails; the batches reach PARALLEL_TOOLS_MAX."""
    gaps: list[str] = []
    calls: dict[str, list[tuple[set, dict, str]]] = {}
    tests = {case["test"] for case in listing["cases"]}
    for case in listing["cases"]:
        for (name, params, values), expect in zip(case["covers"]["calls"], case["covers"]["expect"], strict=True):
            calls.setdefault(name, []).append((set(params), values, expect))
    for tool in listing["tools"]:
        if tool["agent_mark"]:
            continue
        name = tool["name"]
        if tool["test"] not in tests:
            gaps.append(f"tool {name}: no test {tool['test']}")
            continue
        given = calls.get(name, [])
        for param, spec in tool["params"].items():
            if not any(param in params for params, _v, _e in given):
                gaps.append(f"tool {name}: no case gives {param}")
                continue
            for value in spec.get("enum") or []:
                if not any(values.get(param) == value for _p, values, _e in given):
                    gaps.append(f"tool {name}: no case gives {param}={value}")
            if spec.get("type") == "boolean":
                default = bool(spec.get("default") or False)
                if not any(values.get(param) is (not default) for _p, values, _e in given):
                    gaps.append(f"tool {name}: no case gives {param}={str(not default).lower()}")
        if not any(expect == "error" for _p, _v, expect in given):
            gaps.append(f"tool {name}: no refusal or error case")
    width = int(listing.get("settings", {}).get("PARALLEL_TOOLS_MAX") or 0)
    widths = {len(case["covers"]["calls"]) for case in listing["cases"] if case["test"] == "tool.batches"}
    for n in range(1, width + 1):
        if n not in widths:
            gaps.append(f"tool batches: no batch of {n} calls (PARALLEL_TOOLS_MAX is {width})")
    return gaps


def by_name_gaps(kind: str, wanted: list[str], covered: set[str]) -> list[str]:
    """``kind`` items js has that no case covers."""
    return [f"{kind} {name}: no case" for name in wanted if name not in covered]
