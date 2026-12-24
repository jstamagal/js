"""A turn's cfg comes from one consistent view of the REPL's live state.

Commands and turns share the REPL's loop. Each `pair<i>.jsrc` switches the base
URL with /set and the model with /model, so a turn built from one file's
effects always carries a matching `m<i>` and `http://h<i>.invalid`.
"""

from __future__ import annotations

from repl_driver import record_turns, run_on_screen, until

from js.config import from_env


def test_turn_start_waits_for_a_command_that_is_half_applied(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    for i, between in enumerate(("", f"exec cd {tmp_path}; touch halfway; until [ -e release ]; do sleep 0.01; done\n")):
        (tmp_path / f"pair{i}.jsrc").write_text(
            f"set BASE_URL http://h{i}.invalid\n{between}model m{i}\n", encoding="utf-8")
    turns = record_turns(monkeypatch)

    async def script(live):
        await live.enter("/load pair0.jsrc")
        live._pipe.send_text("/load pair1.jsrc\r")
        await until((tmp_path / "halfway").exists, "the file to be half loaded")
        live._pipe.send_text("go\r")
        await until(lambda: "go" in live.scrollback.text, "the prompt to be sent")
        assert turns == []
        (tmp_path / "release").touch()
        await live.idle()

    run_on_screen(monkeypatch, from_env(), script)

    assert [(turn.cfg.model, turn.cfg.provider_base_url) for turn in turns] == [("m1", "http://h1.invalid")]
