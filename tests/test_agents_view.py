"""The operator's agents view and /agents: the same live tree the task tool
reports, one row per subagent nested under the one that started it, grouped
by the state of the main agent's own subagents, with keys and commands that
stop, pause and message any of them by handle."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from task_loop import on_loop, until as _until
from test_task_tree import _start, main  # noqa: F401 - fixture

from js import agents_view, messages as msgs, repl_commands, runtime
from js.repl_state import ReplState
from js.toolkit import task_jobs, task_tree


def _view(context) -> agents_view.AgentsView:
    return agents_view.AgentsView(lambda: task_jobs.jobs(context.task_owner))


def _grown(job: task_jobs.TaskJob) -> bool:
    nodes = {w.prompt: w for w in job.nodes()}
    return ({"dig a", "dig b", "orphan"} <= set(nodes)
            and nodes["spawner"].state == "done"
            and all(task_tree.activity(nodes[p])[0] == "tool" for p in ("dig a", "dig b", "orphan")))


@pytest.fixture
def tree(main, repl_loop):  # noqa: F811 - fixtures
    job = _start(repl_loop, main, ["lead", "spawner"], labels=["lead the dig", "spawn an orphan"])
    _until(lambda: _grown(job), "the tree grew")
    yield main, job

    async def stop() -> None:
        await task_jobs.wait_killed(task_jobs.kill_tree(job), 5)

    on_loop(repl_loop, stop())


def test_rows_nest_under_who_started_them_grouped_by_top_level_state(tree):
    context, job = tree
    view = _view(context)
    sections = dict(view.sections())
    by_prompt = {row.worker.prompt: row for rows in sections.values() for row in rows}
    lead, spawner = job.workers

    # The lead runs, so it and its digs are under Running; the spawner is
    # finished, and the orphan it left running shows beneath it there.
    assert [r.worker for r in sections[agents_view.RUNNING]] == [lead, *lead.descendants()]
    assert [r.worker for r in sections[agents_view.FINISHED]] == [spawner, *spawner.descendants()]
    assert by_prompt["lead"].depth == 0 and by_prompt["dig a"].depth == 1 and by_prompt["orphan"].depth == 1

    # The header counts what the tree holds, the same counts the tool gives.
    header = view.header()
    assert msgs.AGENTS_COUNT_RUNNING.words(n=4) in header and msgs.AGENTS_COUNT_DONE.words(n=1) in header

    # Every row names its handle, readable off the screen.
    text = "".join(fragment for _style, fragment in view.fragments(160))
    for worker in job.nodes():
        assert worker.handle in text and worker.label in text


def test_keys_select_open_message_pause_and_stop_a_subtree(tree):
    context, job = tree
    view = _view(context)
    lead = job.workers[0]
    dig_a, dig_b = lead.descendants()

    view.move(1)
    assert view.current().worker is dig_a
    assert view.message_line().split()[:3] == ["/agents", "send", dig_a.handle]

    # Enter opens a row (its detail shows) and again folds what is beneath it.
    view.selected = lead.handle
    view.toggle()
    assert view.current().detail
    view.toggle()
    assert view.current().folded == 2 and dig_a not in [r.worker for r in view.rows()]
    view.toggle()

    # p pauses the row and everything beneath it; again resumes them.
    view.selected = dig_b.handle
    view.pause()
    _until(lambda: task_tree.activity(dig_b)[0] == "paused", "dig b holds")
    assert dig_b in [r.worker for r in dict(view.sections())[agents_view.RUNNING]]
    view.pause()
    _until(lambda: task_tree.activity(dig_b)[0] == "tool", "dig b carries on")

    # x arms, a second x stops the row and everything beneath it.
    view.selected = lead.handle
    view.stop()
    assert lead.running() and view.armed == lead.handle
    view.stop()
    _until(lambda: not lead.running() and not dig_a.running() and not dig_b.running(), "the lead's tree stopped")
    assert job.workers[1].descendants()[0].running()
    _until(lambda: lead in [r.worker for r in dict(view.sections())[agents_view.FINISHED]], "lead moved to finished")


def test_the_pane_keeps_the_selected_row_in_view(tree):
    context, job = tree
    view = _view(context)
    view.selected = job.nodes()[-1].handle
    lines = "".join(fragment for _style, fragment in view.fragments(120, 6)).splitlines()
    assert len(lines) <= 6
    assert any(job.nodes()[-1].handle in line for line in lines)


def test_agents_commands_act_on_any_node_by_handle(tree, monkeypatch, capsys):
    context, job = tree
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", context)
    state = ReplState()
    lead = job.workers[0]
    dig_a, dig_b = lead.descendants()
    orphan = job.workers[1].descendants()[0]

    assert repl_commands.handle_command("/agents", state, None)
    listed = capsys.readouterr().out
    assert all(worker.handle in listed for worker in job.nodes())

    repl_commands.handle_command(f"/agents send {dig_a.handle} finish", state, None)
    _until(lambda: dig_a.state == "done", "dig a got the message")

    repl_commands.handle_command(f"/agents pause {dig_b.handle}", state, None)
    _until(lambda: task_tree.activity(dig_b)[0] == "paused", "dig b paused")
    repl_commands.handle_command(f"/agents resume {dig_b.handle}", state, None)
    _until(lambda: not dig_b.paused, "dig b resumed")

    capsys.readouterr()
    repl_commands.handle_command(f"/agents stop {job.workers[1].handle}", state, None)
    stopped = capsys.readouterr().out
    # The spawner had finished; its orphan, still running beneath it, stops.
    assert orphan.handle in stopped and orphan.state == "stopped"
    assert lead.running()

    repl_commands.handle_command("/agents stop t999", state, None)
    assert "t999" in capsys.readouterr().out


def test_the_pane_redraws_on_its_own_while_shown_and_its_tree_runs(monkeypatch):
    """Hidden windows ask for no redraw, so the pane keeps itself current."""
    monkeypatch.setattr(agents_view, "RENDER_REUSE_S", 0.01)
    running = SimpleNamespace(running=lambda: True)
    asked = []
    view = agents_view.AgentsView(lambda: jobs, invalidate=lambda: asked.append(view.shown))

    async def watch():
        ticker = asyncio.get_running_loop().create_task(agents_view.tick(view))
        await asyncio.sleep(0.05)
        view.shown = True
        await asyncio.sleep(0.05)
        jobs.clear()
        shown = len(asked)
        await asyncio.sleep(0.05)
        ticker.cancel()
        return shown

    jobs = [running]
    shown = asyncio.run(watch())
    assert asked and all(asked)
    assert len(asked) == shown
