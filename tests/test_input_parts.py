"""Pastes and images in the input line of the real REPL screen: each is one
character of the line, drawn as its label, and text that reads like a label
is only text."""

from __future__ import annotations

import base64
import json
import shlex
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import run_on_screen, until

from js import pastes, repl, runtime, settings, subagent_windows
from js.config import from_env

START, END = "\x1b[200~", "\x1b[201~"
BACKSPACE, LEFT, UP, CTRL_V = "\x7f", "\x1b[D", "\x1b[A", "\x16"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)
LONG = "\n".join(f"row {n}" for n in range(40))


@pytest.fixture(autouse=True)
def _first_part_is_number_one(monkeypatch):
    monkeypatch.setattr(pastes, "_kept", [])


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return replace(from_env(), session_file=tmp_path / "session.jsonl", history_file=tmp_path / "history.jsonl",
                   vision_enabled=True)


@pytest.fixture
def sent(monkeypatch):
    """The user message of each turn the main chat ran."""
    ran: list[dict] = []

    async def turn(cfg, system, messages, *args, **kwargs):
        ran.append(messages[-1])

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    return ran


def _live(tmp_path, **changed) -> dict:
    live = settings.seed_defaults()
    (tmp_path / "clip.png").write_bytes(PNG)
    changed = {"PASTE_IMAGE_COMMAND": f"cat {shlex.quote(str(tmp_path / 'clip.png'))}", **changed}
    for key, value in changed.items():
        settings.set_dotted(live, settings.spec_for(key).path, value)
    return live


def _run(monkeypatch, cfg, tmp_path, script, **changed):
    run_on_screen(monkeypatch, cfg, script, columns=100, history=repl._repl_history(cfg), live_settings=_live(tmp_path, **changed))


async def _type(live, keys: str, wanted: str) -> None:
    """Type ``keys``; the screen's input row then reads ``wanted``."""
    live._pipe.send_text(keys)

    def drawn() -> bool:
        live.paint()
        return any(row.endswith(wanted) for row in live.screen_rows())
    await until(drawn, f"{wanted!r} on screen")


async def _send(live, sent: list, turns: int) -> None:
    live._pipe.send_text("\r")
    await until(lambda: len(sent) == turns, f"turn {turns}")
    await live.idle()


def test_backspace_takes_a_paste_whole_and_the_cursor_steps_over_it(monkeypatch, cfg, tmp_path, sent):
    async def script(live):
        await _type(live, "look " + START + "x" * 6000 + END + "!", "look [paste #1 6000 chars]!")
        # Two steps left of the end is left of the paste.
        await _type(live, LEFT + LEFT + "at ", "look at [paste #1 6000 chars]!")
        cursor = live.app.renderer.last_rendered_screen.get_cursor_position(live.app.layout.current_window)
        assert live.screen_rows()[cursor.y][cursor.x:].startswith("[paste #1")
        await _type(live, "\x1b[C" + BACKSPACE, "look at !")
        await _send(live, sent, 1)

    _run(monkeypatch, cfg, tmp_path, script)
    assert sent[0]["content"] == "look at !"


def test_a_paste_is_sent_whole_kept_whole_in_the_history_and_recalled(monkeypatch, cfg, tmp_path, sent):
    async def script(live):
        await _type(live, "see " + START + LONG + END, "see [paste #1 +40 lines]")
        await _send(live, sent, 1)
        assert "see [paste #1 +40 lines]" in live.scrollback.text and "row 7" not in live.scrollback.text
        await _type(live, UP, "see [paste #1 +40 lines]")
        await _send(live, sent, 2)

    _run(monkeypatch, cfg, tmp_path, script)
    assert [message["content"] for message in sent] == [f"see {LONG}"] * 2
    entries = [json.loads(line)["text"] for line in cfg.history_file.read_text(encoding="utf-8").splitlines()]
    assert entries[0] == f"see {LONG}"


def test_text_that_quotes_a_label_is_only_text(monkeypatch, cfg, tmp_path, sent):
    quoted = "it said [paste #1 +40 lines] and [image #1]"

    async def script(live):
        await _type(live, START + LONG + END, "[paste #1 +40 lines]")
        await _type(live, CTRL_V, "[paste #1 +40 lines][image #1]")
        await _send(live, sent, 1)
        await _type(live, START + quoted + END, quoted)
        await _send(live, sent, 2)
        await _type(live, quoted, quoted)
        await _send(live, sent, 3)

    _run(monkeypatch, cfg, tmp_path, script)
    assert "media" in sent[0]
    for message in sent[1:]:
        assert message["content"] == quoted and "media" not in message


def test_an_image_goes_with_its_line_and_with_the_line_recalled(monkeypatch, cfg, tmp_path, sent):
    async def script(live):
        await _type(live, "what is " + CTRL_V, "what is [image #1]")
        await _send(live, sent, 1)
        await _type(live, UP, "what is [image #1]")
        await _send(live, sent, 2)
        await _type(live, "and " + CTRL_V, "and [image #2]")
        await _type(live, BACKSPACE + "?", "and ?")
        await _send(live, sent, 3)

    _run(monkeypatch, cfg, tmp_path, script)
    for message in sent[:2]:
        # The label stays in the text, and the note of the image follows it.
        assert message["content"].startswith("what is [image #1]\n\nVISUAL_FILE [image #1] mime=image/png")
        assert len(message["media"]) == 1
    assert sent[2]["content"] == "and ?" and "media" not in sent[2]


def test_a_path_in_a_paste_attaches_when_the_file_exists(monkeypatch, cfg, tmp_path, sent):
    (tmp_path / "notes.txt").write_text("the notes", encoding="utf-8")

    async def script(live):
        await _type(live, START + LONG + "\n@notes.txt @nothing.txt" + END, "[paste #1 +41 lines]")
        await _send(live, sent, 1)

    _run(monkeypatch, cfg, tmp_path, script)
    assert "the notes" in sent[0]["content"] and "@nothing.txt" in sent[0]["content"]


def test_a_command_and_a_subagent_get_the_label_as_text(monkeypatch, cfg, tmp_path, sent):
    got: list[str] = []
    monkeypatch.setattr(subagent_windows.SubagentWindow, "send", lambda window, text: got.append(text))

    async def script(live):
        await live.enter("/window new")
        await until(lambda: live.windows.current == 2, "window 2")
        await _type(live, "look " + CTRL_V, "look [image #1]")
        live._pipe.send_text("\r")
        await until(lambda: got, "the line to reach the window")
        await _type(live, "/window name " + CTRL_V, "/window name [image #2]")
        live._pipe.send_text("\r")
        # A name is one word, so "#2]" is no op: the command read the label.
        await until(lambda: "#2]" in live.windows.view(2).scrollback.text.split("/window name")[-1][20:], "the refusal")

    _run(monkeypatch, cfg, tmp_path, script)
    assert got == ["look [image #1]"] and not sent


def test_ex_commands_read_and_write_the_real_text(monkeypatch, cfg, tmp_path, sent):
    (tmp_path / "quoted.txt").write_text("a file with [paste #1 +40 lines]", encoding="utf-8")
    seen = tmp_path / "seen.txt"
    editor = tmp_path / "editor.py"
    editor.write_text("import pathlib, sys\n"
                      "path = pathlib.Path(sys.argv[-1])\n"
                      f"pathlib.Path({str(seen)!r}).write_text(path.read_text())\n"
                      "path.write_text('edited: ' + path.read_text().replace('row 3\\n', ''))\n", encoding="utf-8")

    async def script(live):
        def buffer() -> str:
            return live.app.layout.get_buffer_by_name("DEFAULT_BUFFER").text

        await _type(live, START + LONG + END + " " + CTRL_V, "[paste #1 +40 lines] [image #1]")
        live._pipe.send_text("\x1b")
        await until(lambda: live.app.vi_state.input_mode.name == "NAVIGATION", "normal mode")
        live._pipe.send_text(f":w {tmp_path / 'out.txt'}\r")
        await until((tmp_path / "out.txt").exists, ":w")
        live._pipe.send_text(":e\r")
        await until(lambda: buffer().startswith("edited: "), ":e")
        live._pipe.send_text(f":r {tmp_path / 'quoted.txt'}\r")
        await until(lambda: "a file with" in buffer(), ":r")
        live._pipe.send_text(":x\r")
        await until(lambda: sent, "the turn")

    _run(monkeypatch, cfg, tmp_path, script, EDITING_MODE="vi",
         EDITOR_PROGRAM=f"{sys.executable} {editor}")
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == f"{LONG} [image #1]\n"
    assert seen.read_text(encoding="utf-8") == f"{LONG} [image #1]"
    [message] = sent
    text = message["content"]
    assert "edited: row 0" in text and "row 2\nrow 4" in text
    assert text.count("a file with [paste #1 +40 lines]") == 1
    # The image is still the image after the editor.
    assert len(message["media"]) == 1


def test_a_private_character_in_a_paste_never_stands_for_a_part(monkeypatch, cfg, tmp_path, sent):
    async def script(live):
        await _type(live, START + LONG + END, "[paste #1 +40 lines]")
        await _type(live, " " + START + "\U00100000" + END + ".", "[paste #1 +40 lines] \ufffd.")
        await _send(live, sent, 1)

    _run(monkeypatch, cfg, tmp_path, script)
    assert sent[0]["content"] == f"{LONG} \ufffd."


def test_the_history_file_of_an_image_line_holds_its_label(monkeypatch, cfg, tmp_path, sent):
    async def script(live):
        await _type(live, CTRL_V, "[image #1]")
        await _type(live, " it", "[image #1] it")
        await _send(live, sent, 1)

    _run(monkeypatch, cfg, tmp_path, script)
    assert Path(cfg.history_file).read_text(encoding="utf-8").count("[image #1] it") == 1
