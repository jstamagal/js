"""A worker process (`js.worker_main`) whose model is a script: run as
``python -I tests/fake_worker_entry.py`` by a hub given that ``argv``.

It reads the payload from stdin, patches `model_client.stream_model_async`
to play the JSON file the payload names as ``fake_script``, then runs
`worker_main.main` on the payload. The script is ``{"calls": [step, ...]}``,
one step per model call, in order; a step may:

- ``text``: answer this (streamed through ``on_text``), default "";
- ``sleep``: take this many seconds first;
- ``spawn``: start this command in a session of its own, as a tool's
  daemon would, and write its pid to ``pid_file``;
- ``ignore_cancel``: not end when cancelled, keep sleeping;
- ``ignore_term``: ignore SIGTERM from here on;
- ``exit``: end the process with this code mid-call.

It also gives the worker the mode ``model``: one model call on the run's
Config, its text the result."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from turn_driver import reply  # noqa: E402

from js import model_client, worker_main  # noqa: E402


def scripted(steps: list[dict]):
    calls = iter(steps)

    async def stream_model_async(*, on_text, **_kwargs):
        step = next(calls)
        if step.get("ignore_term"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if "spawn" in step:
            child = subprocess.Popen(step["spawn"], start_new_session=True,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            Path(step["pid_file"]).write_text(str(child.pid))
        if "exit" in step:
            sys.stdout.flush()
            os._exit(step["exit"])
        if step.get("ignore_cancel"):
            while True:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    print("fake worker: cancel ignored", flush=True)
        await asyncio.sleep(step.get("sleep", 0))
        text = step.get("text", "")
        if text:
            on_text(text)
        return reply(text=text)

    return stream_model_async


async def model_mode(run: worker_main.WorkerRun) -> str:
    cfg = run.cfg
    result = await model_client.stream_model_async(
        model_id=cfg.model, provider_id=cfg.provider_id, provider_base_url=cfg.provider_base_url,
        provider_api_key=cfg.provider_api_key, messages=[], tools=None, max_output_tokens=None,
        reasoning_effort=None, on_text=lambda _text: None)
    return result.text


def main() -> int:
    data = json.load(sys.stdin)
    script = json.loads(Path(data["fake_script"]).read_text())
    model_client.stream_model_async = scripted(script["calls"])
    worker_main.MODES["model"] = model_mode
    return worker_main.main(data)


if __name__ == "__main__":
    sys.exit(main())
