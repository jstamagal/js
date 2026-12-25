"""One run of an in-process mark, inside the js under test.

    python -m jsmark.child MARK --work DIR --out FILE [--test PATTERN ...] [--list]

The runner starts this with the js under test first on PYTHONPATH and the
bench's home as JS_HOME. Each case's samples go to ``--out`` as one JSON
line (``{"id", "samples", "wrong"}``, and with ``--counts`` what each cost); ``--list`` writes the enumeration
instead: what that js can do and what each case exercises, which the
completeness tests read. js's own output goes to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import counters, data, results, standins
from .cases import Case, matches, measure


def start_http(root: Path) -> tuple[subprocess.Popen, int]:
    """The stand-in web service, ended with this process (PR_SET_PDEATHSIG)."""
    import ctypes
    import signal as _signal

    def die_with_parent() -> None:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, _signal.SIGTERM)

    proc = subprocess.Popen([sys.executable, "-m", "jsmark.standins", "http", str(root)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, preexec_fn=die_with_parent)
    return proc, int(proc.stdout.readline())


def tool_env(work: Path):
    """Everything Tool Mark's cases run against, built once per run."""
    from . import jsapi
    from .marks import tool as tool_mark

    js = jsapi.load()
    ws = data.workspace(work / "ws")
    import shutil

    shutil.rmtree(ws / "scratch", ignore_errors=True)
    shutil.rmtree(work / "chats", ignore_errors=True)
    (ws / "scratch").mkdir()
    if os.environ.get("JSMARK_HTTP_PORT"):
        http, port = None, int(os.environ["JSMARK_HTTP_PORT"])   # the runner's, outside the profile's scope
    else:
        http, port = start_http(ws)
    standins.redirect_search(port)
    import typesafe_sdk

    from js.toolkit import web_search

    typesafe_sdk.TypeSafeClient = standins.JevClient      # the jev tool imports it at each call
    # grok_search goes through a login that lists its model; the bench home has none.
    base, key = f"http://127.0.0.1:{port}", "jsmark-standin-key"
    if hasattr(web_search, "GrokLookup"):
        route = web_search.routing.ModelRoute(model="", provider_id="xai", base_url=base, api_key=key)
        web_search._grok_logins = lambda *models: {"xai": route}
        os.environ["JS_GROK_SEARCH_MODEL"] = "grok-4.7-build-fast"   # unset in stock, and the tool is off then
        web_search.GrokLookup._run = lambda lookup: (
            lookup.lists.update(xai=[lookup.models[0]]), setattr(lookup, "offered", True), lookup.heard.set())
    elif hasattr(web_search, "routing"):
        route = web_search.routing.ModelRoute(model="grok", provider_id="cpa", base_url=base, api_key=key)
        web_search._grok_route = lambda context: (route, "")
    else:                                    # the js 100 stands for
        web_search._grok_route = lambda context: (base, key, "")
    # browse hands obscura a fixed settle window (a constant, not a setting);
    # timed as written every browse case would measure that sleep.
    web_search._BROWSE_SETTLE_SECONDS = 0
    os.chdir(ws)
    cfg, registry = jsapi.settle(js, ws)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    env = tool_mark.Env(ws=ws, work=work, http=port, cfg=cfg, registry=registry, loop=loop, js=js)
    return env, http


def enumerate_tool(env) -> dict:
    from .marks import tool as tool_mark

    tools = []
    for tool in env.registry.tools:
        spec = tool.openai_spec()["function"]["parameters"]
        tools.append({"name": tool.name, "source": tool.source, "agent_mark": tool_mark.agent_mark_tool(tool),
                      "test": f"tool.{tool_mark.test_name(tool.name)}",
                      "required": list(spec.get("required") or []),
                      "params": {k: {"type": v.get("type"), "enum": v.get("enum"), "default": v.get("default")}
                                 for k, v in spec.get("properties", {}).items()}})
    # tool_discovery is built per surface, not held in the registry
    surface = env.js.lazy_surface(env)
    discovery = surface.by_name.get("tool_discovery")
    if discovery is not None:
        spec = discovery.openai_spec()["function"]["parameters"]
        tools.append({"name": "tool_discovery", "source": "surface", "agent_mark": False,
                      "test": "tool.tool-discovery", "required": list(spec.get("required") or []),
                      "params": {k: {"type": v.get("type"), "enum": v.get("enum"), "default": v.get("default")}
                                 for k, v in spec.get("properties", {}).items()}})
    return {"tools": tools, "settings": {name: env.js.setting(name) for name in
                                         ("PARALLEL_TOOLS_MAX", "TOOL_RESULT_INLINE_MAX", "TOOL_RESULT_MAX")}}


def build(mark: str, work: Path, args) -> tuple[list[Case], dict, list]:
    if mark == "tool":
        from .marks import tool as tool_mark

        env, http = tool_env(work)
        return tool_mark.cases(env), (enumerate_tool(env) if args.list else {}), [p for p in (http,) if p]
    if mark == "prompt":
        from .marks import prompt as prompt_mark

        return prompt_mark.cases(work), (prompt_mark.enumerate_surface() if args.list else {}), []
    if mark == "agent":
        from .marks import agent as agent_mark

        built = agent_mark.cases(work)
        return built, (agent_mark.enumerate_surface(built) if args.list else {}), []
    raise SystemExit(f"jsmark.child: no in-process mark {mark!r}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mark")
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--test", action="append", default=[])
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--counts", action="store_true")
    args = ap.parse_args(argv)
    counter = counters.Counter() if args.counts else None      # before js starts a thread
    import faulthandler
    import signal

    # `kill -USR1` prints every thread's stack to stderr: where a stuck case is.
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    out = open(args.out, "a", encoding="utf-8")  # noqa: SIM115 - closed at exit
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    from js import paths

    paths.configure_home(os.environ["JS_HOME"])
    started = time.perf_counter()
    cases, listing, procs = build(args.mark, work, args)
    try:
        if args.list:
            listing["cases"] = [{"id": c.id, "test": c.test, "covers": c.covers} for c in cases]
            out.write(json.dumps({"listing": listing}) + "\n")
            return 0
        chosen = [c for c in cases if matches(c.test, args.test) or matches(c.id, args.test)]
        for case in chosen:
            began = time.perf_counter()
            try:
                samples, wrong, counts = measure(case, counter)
            except Exception as exc:  # noqa: BLE001 - a case that raises is a wrong result, named
                samples, wrong, counts = [], f"raised {type(exc).__name__}: {exc}"[:300], []
            if case.finish is not None:
                try:
                    case.finish()
                except Exception as exc:  # noqa: BLE001
                    wrong = wrong or f"could not stop what it left running: {exc}"[:300]
            wrong = results.anonymous(wrong)
            out.write(json.dumps({"id": case.id, "samples": [round(s, 4) for s in samples], "wrong": wrong,
                                  "counts": counts, "wall": round(time.perf_counter() - began, 3)}) + "\n")
            out.flush()
        out.write(json.dumps({"done": True, "seconds": round(time.perf_counter() - started, 3),
                              "cases": len(chosen)}) + "\n")
        return 0
    finally:
        out.close()
        sys.stdout = real_stdout
        for proc in procs:
            proc.terminate()


if __name__ == "__main__":
    import atexit

    code = main()
    # js's exit handlers stop the kernels it started;
    # then the process ends without waiting on threads a tool left running.
    atexit._run_exitfuncs()
    sys.stdout.flush()
    os._exit(code)
