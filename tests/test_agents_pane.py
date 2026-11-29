"""The agents pane on the REPL screen: Ctrl-W a brings it up with the focus,
its keys move between agents and put a message to the selected one on the
input line, and it stays on screen while the operator types."""

from __future__ import annotations

import asyncio
from pathlib import Path

from prompt_toolkit.application import create_app_session
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from js import agents_view, screen
from js.toolkit import task_jobs


def _job() -> task_jobs.TaskJob:
    job = task_jobs.TaskJob("t1", "worker", 2, 0, Path("/nonexistent/result"), "owner")
    job.workers = [task_jobs.Worker(job, 1, "alpha"), task_jobs.Worker(job, 2, "beta")]
    for worker in job.workers:
        worker.begin()
    return job


def _drive(keys: list[str], view: agents_view.AgentsView) -> tuple[list[str], list[bool]]:
    lines: list[str] = []
    shown: list[bool] = []

    async def on_line(line: str) -> None:
        lines.append(line)

    async def main() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            app, _scrollback = screen.build_app(
                prompt="> ", history=InMemoryHistory(), completer=None,
                on_line=on_line, on_interrupt=lambda: None, on_eof=lambda: None, agents=view,
            )
            task = asyncio.ensure_future(app.run_async())
            for chunk in keys:
                await asyncio.sleep(0.05)
                pipe.send_text(chunk)
                await asyncio.sleep(0.05)
                shown.append(view.shown)
            await asyncio.sleep(0.2)
            app.exit()
            await task

    asyncio.run(main())
    return lines, shown


def test_the_agents_key_brings_the_pane_up_and_m_messages_the_selected_agent():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])

    lines, shown = _drive(["\x17a", "j", "m", "hello\r"], view)

    assert shown[0] is True
    assert view.current().worker is job.workers[1]
    assert lines == [f"/agents send {job.workers[1].handle} hello"]
    # Typing at the input line leaves the pane up.
    assert shown[-1] is True


def test_q_closes_the_pane_and_the_keys_go_back_to_the_input_line():
    job = _job()
    view = agents_view.AgentsView(lambda: [job])

    lines, shown = _drive(["\x17a", "q", "jq\r"], view)

    assert shown[:2] == [True, False]
    assert lines == ["jq"]
