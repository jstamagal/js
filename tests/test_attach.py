from __future__ import annotations

import asyncio
import base64
import io
import json
import queue
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import ai
import pytest
from prompt_toolkit.application import create_app_session, get_app
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from repl_driver import WAIT_TIMEOUT, record_turns, repl_state, run_async, turn_stub, within
from turn_driver import config, js, reply

from js import (
    attach,
    cli,
    compaction_summary,
    context_budget,
    context_window,
    history_record,
    media,
    messages as msgs,
    owning_loop,
    paths,
    prompt_run,
    repl,
    repl_commands,
    run_assembly,
    runtime,
    screen,
)
from js.config import Config
from js.memory import append_message, load_replay_messages
from js.repl_state import ReplState

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def _cfg(tmp_path: Path, *, model: str = "offline-test-model", vision: bool = False) -> Config:
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "01.md").write_text("SYSTEM\n", encoding="utf-8")
    return config(tmp_path, model=model, prompts_dir=prompts, vision_enabled=vision)


def test_prompt_file_text_attachment_inlines_content(monkeypatch, tmp_path, capsys):
    note = tmp_path / "notes.md"
    note.write_text("alpha\nbeta\n", encoding="utf-8")
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="TEXT_OK")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    actual = js(monkeypatch, "--file", str(note), "-p", "summarize")

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "TEXT_OK"
    assert seen and "summarize" in seen[0]
    assert str(note) in seen[0]
    assert "alpha\nbeta" in seen[0]
    persisted = load_replay_messages(cfg.session_file)
    assert persisted[0] == {"role": "user", "content": seen[0]}


@pytest.mark.parametrize(("window", "whole"), [(100_000, True), (400, False)])
def test_headless_attachment_budget_uses_the_model_window(monkeypatch, tmp_path, window, whole):
    note = tmp_path / "note.txt"
    text = "UNIQUE PREFIX\n" + "x" * 2_000 + "UNIQUE SUFFIX"
    note.write_text(text, encoding="utf-8")
    cfg = replace(_cfg(tmp_path), max_output_tokens=0, settings={
        "CONTEXT_SIZE_PER_MODEL": {"offline-test-model": window},
        "CONTEXT_SIZE_UNKNOWN": 100_000,
        "COMPACTION_HEADROOM_TOKENS": 0,
    })
    seen = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="ok")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    assert js(monkeypatch, "--file", str(note), "-p", "summarize") == 0
    [content] = seen
    assert "UNIQUE PREFIX" in content
    assert ("UNIQUE SUFFIX" in content) is whole
    # A cut file says how much of it the model got.
    kept = next(n for n in range(len(text), 0, -1) if text[:n] in content)
    assert whole or str(kept) in content


def test_a_chat_past_the_compaction_line_gets_a_file_that_fits_whole(monkeypatch, tmp_path):
    """The chat sits past COMPACTION_START_AT, under the hard input limit: the
    attached file fits in what is left, goes whole, and the request carries
    it with the chat as it was, nothing compacted first."""
    note = tmp_path / "note.txt"
    note.write_text("FIRST LINE\n" + "word " * 800 + "\nLAST LINE\n", encoding="utf-8")
    cfg = replace(_cfg(tmp_path), max_output_tokens=0, settings={
        "CONTEXT_SIZE_PER_MODEL": {"offline-test-model": 100_000},
        "COMPACTION_HEADROOM_TOKENS": 0,
        "COMPACTION_START_AT": 0.8,
    })
    history = "h" * 340_000  # 85,000 tokens of the 100,000
    append_message(cfg.session_file, {"role": "user", "content": history})
    append_message(cfg.session_file, {"role": "assistant", "content": "noted"})
    seen = []

    def stream_model_stub(**kwargs):
        seen.append(list(kwargs["messages"]))
        return reply(text="ok")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    assert js(monkeypatch, "-n", "--file", str(note), "-p", "quote the last line") == 0
    [request] = seen
    assert request[1].parts[0].text == history
    sent = request[-1].parts[0].text
    assert note.read_text(encoding="utf-8") in sent


def test_first_repl_attachment_is_cut_to_the_model_window(monkeypatch, tmp_path):
    note = tmp_path / "note.txt"
    note.write_text("UNIQUE PREFIX\n" + "x" * 2_000 + "UNIQUE SUFFIX", encoding="utf-8")
    cfg = replace(_cfg(tmp_path), max_output_tokens=0, settings={
        "CONTEXT_SIZE_PER_MODEL": {"offline-test-model": 400},
        "CONTEXT_SIZE_UNKNOWN": 100_000,
        "COMPACTION_HEADROOM_TOKENS": 0,
    })
    seen = []

    def turn(cfg, system, messages, *_args, **_kwargs):
        seen.append(messages[-1]["content"])

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(turn))
    run_async(monkeypatch, cfg, [f"summarize @{note}"], wait=True)
    [content] = seen
    assert str(note) in content
    assert "UNIQUE PREFIX" in content
    assert "UNIQUE SUFFIX" not in content


def test_a_prompt_runs_at_words_are_text_and_attach_nothing(monkeypatch, tmp_path, capsys):
    note = tmp_path / "prompt.txt"
    note.write_text("review these commits\n", encoding="utf-8")
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="AT_OK")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    text = f"look at @{note} and @pytest.mark.parametrize(command, [1])"
    assert js(monkeypatch, "-p", text) == 0
    assert seen[0] == text
    assert "review these commits" not in seen[0]


def test_repl_repeated_large_file_mentions_stay_small_across_compaction(monkeypatch, tmp_path, capsys):
    large = tmp_path / "large.txt"
    marker = "synthetic attachment contents"
    large.write_text(f"{marker}\n" + "synthetic text\n" * 733_334)
    small = tmp_path / "small.txt"
    small.write_text("small attachment contents")
    cfg = replace(_cfg(tmp_path), settings={
        "CONTEXT_SIZE": 1_000_000,
        "COMPACTION_AUTO": False,
        "COMPACTION_KEEP_RECENT_TOKENS": 1,
    })
    summarize = AsyncMock(return_value="synthetic summary")
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    seen = []

    def run_turn_stub(_cfg, _system, messages, _telemetry, **kwargs):
        assert not kwargs["tool_registry"].openai_specs()
        seen.append([message["content"] for message in messages])
        messages.append({"role": "assistant", "content": "synthetic reply " * 100})

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))
    mention = f"inspect @{large} @{small}"
    run_async(monkeypatch, cfg, [mention, "another turn", "/compact", mention, mention, "exit"], wait=True)

    summarize.assert_awaited_once()
    assert len(seen) == 4
    assert any("synthetic summary" in content for content in seen[2])
    for index in (0, 2, 3):
        request = "\n".join(seen[index])
        assert len(request) < 10_000
        assert marker not in request
        assert str(large) in seen[index][-1]
        assert "small attachment contents" in seen[index][-1]
    assert str(large) in capsys.readouterr().out


def test_repl_a_big_file_is_referenced_and_a_one_shot_file_goes_in(tmp_path):
    big = tmp_path / "big.log"
    big.write_bytes(b"A" * 101)
    cfg = replace(_cfg(tmp_path), attachment_inline_max=100)
    repl = attach.build_user_message("read", ["big.log"], cfg, cwd=tmp_path, room=_room(200),
                                     reference_over=cfg.attachment_inline_max)["content"]
    assert str(big) in repl and "101" in repl.replace(str(big), "") and "A" * 50 not in repl
    one_shot = attach.build_user_message("read", ["big.log"], cfg, cwd=tmp_path, room=_room(200))["content"]
    assert "A" * 101 in one_shot


def _sent(monkeypatch, tmp_path, argv: list[str], stdin: bytes | None = None) -> tuple[int, list[str]]:
    """What a `js` run of ``argv`` exits with and the user text the model got."""
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="OK")

    class PipedStdin:
        buffer = io.BytesIO(stdin or b"")
        encoding, errors = "utf-8", "strict"

        def isatty(self):
            return stdin is None

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)
    monkeypatch.setattr(cli.sys, "stdin", PipedStdin())
    return cli.main(argv), seen


def test_numbered_prompts_and_files_go_in_by_number(monkeypatch, tmp_path):
    one, two = tmp_path / "file.txt", tmp_path / "file2.txt"
    one.write_text("FIRST FILE\n")
    two.write_text("SECOND FILE\n")
    code, seen = _sent(monkeypatch, tmp_path, [
        "-p1", "Read this.", "-f0", str(one), "-p1", "Write a short summary", "-f2", str(two),
        "-p3", "summarize this as well"])
    assert code == 0
    text = seen[0]
    marks = ["FIRST FILE", "Read this.", "Write a short summary", "SECOND FILE", "summarize this as well"]
    assert [text.index(mark) for mark in marks] == sorted(text.index(mark) for mark in marks)
    assert str(one) in text and str(two) in text


def test_a_numbered_prompt_of_dash_is_stdin_in_its_place(monkeypatch, tmp_path):
    code, seen = _sent(monkeypatch, tmp_path, ["-p1", "Read the above. Summarize", "-p0", "-"],
                       stdin=b"piped words\n")
    assert code == 0
    assert seen[0].index("piped words") < seen[0].index("Read the above. Summarize")


@pytest.mark.parametrize("prompt", [[], ["-p", ""], ["-p", " "]])
def test_an_empty_stdin_attachment_is_no_message(monkeypatch, tmp_path, prompt):
    code, seen = _sent(monkeypatch, tmp_path, [*prompt, "-f", "-"], stdin=b"")
    assert (code, seen) == (2, [])
    code, seen = _sent(monkeypatch, tmp_path, ["-p", "read it", "-f", "-"], stdin=b"")
    assert code == 0 and "read it" in seen[0]


def test_piped_text_no_numbered_piece_takes_goes_last(monkeypatch, tmp_path):
    code, seen = _sent(monkeypatch, tmp_path, ["-p0", "Summarize the text below"], stdin=b"the body\n")
    assert code == 0
    assert seen[0].index("Summarize the text below") < seen[0].index("the body")


def test_numbered_and_plain_prompt_flags_do_not_mix(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        _sent(monkeypatch, tmp_path, ["-p1", "a", "-p", "b"])
    assert exit_info.value.code == 2
    assert msgs.PIECES_MIXED.text() in capsys.readouterr().err


def test_a_numbered_file_flag_needs_a_file(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit):
        _sent(monkeypatch, tmp_path, ["-p0", "a", "-f1"])
    assert msgs.PIECE_NEEDS_FILE.text(option="-f1") in capsys.readouterr().err


def test_a_number_with_more_glued_on_is_still_refused(monkeypatch, tmp_path, capsys):
    with pytest.raises(SystemExit):
        _sent(monkeypatch, tmp_path, ["-p1foo"])
    assert msgs.UNKNOWN_OPTION.text(option="-p1foo") in capsys.readouterr().err


def test_prompt_dash_file_reads_stdin_bytes_as_attachment(monkeypatch):
    calls: list[dict] = []

    class StdinStub:
        buffer = io.BytesIO(b"pasted attachment\n")

        def isatty(self):
            return False

        def read(self):  # pragma: no cover - -f - must consume buffer bytes instead
            raise AssertionError("text stdin reader should not be used for -f -")

    monkeypatch.setattr(prompt_run, "run", lambda prompt, **kwargs: calls.append({"prompt": prompt, **kwargs}) or 0)
    monkeypatch.setattr(cli.sys, "stdin", StdinStub())

    assert cli.main(["-f", "-", "-p", "summarize paste"]) == 0
    assert calls[0]["prompt"] == "summarize paste"
    assert calls[0]["stdin_attachment"] == b"pasted attachment\n"


def test_prompt_stdin_attachment_reaches_the_model(monkeypatch, tmp_path, capsys):
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="STDIN_FILE_OK")

    class PipedStdin:
        buffer = io.BytesIO(b"pasted attachment\n")

        def isatty(self):
            return False

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)
    monkeypatch.setattr(cli.sys, "stdin", PipedStdin())

    actual = cli.main(["--file", "-", "-p", "summarize paste"])

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "STDIN_FILE_OK"
    assert seen and attach.STDIN_ATTACHMENT_NAME in seen[0]
    assert "pasted attachment" in seen[0]


def test_history_to_ai_messages_preserves_user_file_part():
    content = [
        ai.types.messages.TextPart(text="VISUAL_FILE image.png mime=image/png size=1 bytes"),
        ai.types.messages.FilePart(data=_TINY_PNG, media_type="image/png"),
    ]

    messages = history_record.history_to_ai_messages("", [{"role": "user", "content": content}])

    assert len(messages) == 1
    assert messages[0].role == "user"
    assert isinstance(messages[0].parts[0], ai.types.messages.TextPart)
    assert isinstance(messages[0].parts[1], ai.types.messages.FilePart)
    assert messages[0].parts[1].data == _TINY_PNG
    assert messages[0].parts[1].media_type == "image/png"


def test_prompt_file_image_attachment_sends_file_part_and_persists_stub(monkeypatch, tmp_path, capsys):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    cfg = _cfg(tmp_path, model="vision-test-gemma4", vision=True)
    seen: list[ai.messages.Message] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1])
        return reply(text="IMAGE_OK")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    actual = js(monkeypatch, "--file", str(image), "-p", "what is this?")

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "IMAGE_OK"
    assert seen and seen[0].role == "user"
    text_part = seen[0].parts[0]
    file_part = seen[0].parts[1]
    assert isinstance(text_part, ai.types.messages.TextPart)
    assert "what is this?" in text_part.text
    assert str(image) in text_part.text
    assert isinstance(file_part, ai.types.messages.FilePart)
    assert file_part.data == _TINY_PNG
    assert file_part.media_type == "image/png"

    persisted = load_replay_messages(cfg.session_file)
    assert persisted[0]["role"] == "user"
    assert isinstance(persisted[0]["content"], str)
    assert str(image) in persisted[0]["content"]
    assert base64.b64encode(_TINY_PNG).decode("ascii") not in persisted[0]["content"]


def test_prompt_file_image_vision_off_falls_back_to_text(monkeypatch, tmp_path, capsys):
    image = tmp_path / "pixel.png"
    image.write_bytes(_TINY_PNG)
    cfg = _cfg(tmp_path, model="offline-test-model", vision=False)
    seen: list[ai.messages.Message] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1])
        return reply(text="NO_VISION_OK")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    actual = js(monkeypatch, "--file", str(image), "-p", "what is this?")

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "NO_VISION_OK"
    assert len(seen[0].parts) == 1
    assert isinstance(seen[0].parts[0], ai.types.messages.TextPart)
    text = seen[0].parts[0].text
    assert "what is this?" in text and str(image) in text
    # The model is told it did not get the image: a run that sends it says something else.
    sent = attach.build_user_message("what is this?", [str(image)], replace(cfg, vision_enabled=True))
    assert text != sent["content"]
    assert load_replay_messages(cfg.session_file)[0]["content"] == text


def test_repl_at_file_attaches_text_file(monkeypatch, tmp_path, capsys):
    note = tmp_path / "notes.txt"
    note.write_text("repl attachment\n", encoding="utf-8")
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def run_turn_stub(_cfg, _system, messages, _telemetry, **kwargs):
        seen.append(messages[-1]["content"])

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn_stub(run_turn_stub))

    run_async(monkeypatch, cfg, [f"summarize @{note}", "exit"], wait=True)

    # Position-aware @token removal leaves the separator space that preceded the
    # token untouched (byte-for-byte outside the removed span) — unlike the old
    # ' '.join(tokens) rebuild, which collapsed it away.
    assert seen and "summarize " in seen[0]
    assert str(note) in seen[0] and f"@{note}" not in seen[0]
    assert "repl attachment" in seen[0]
    assert load_replay_messages(cfg.session_file)[0] == {"role": "user", "content": seen[0]}


def test_prompt_file_binary_attachment_uses_descriptor(monkeypatch, tmp_path, capsys):
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\x00\x01\x02\x03")
    cfg = _cfg(tmp_path)
    seen: list[str] = []

    def stream_model_stub(**kwargs):
        seen.append(kwargs["messages"][-1].parts[0].text)
        return reply(text="BINARY_OK")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    actual = js(monkeypatch, "--file", str(binary), "-p", "inspect")

    assert actual == 0
    assert capsys.readouterr().out.splitlines()[0] == "BINARY_OK"
    assert str(binary) in seen[0]
    assert "application/octet-stream" in seen[0]
    assert "\x01\x02" not in seen[0]
    assert load_replay_messages(cfg.session_file)[0]["content"] == seen[0]


def test_missing_attachment_fails_without_model_call(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)

    def stream_model_stub(**kwargs):  # pragma: no cover - must not be called
        raise AssertionError("model should not be called for a missing attachment")

    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_model_stub)

    actual = js(monkeypatch, "--file", str(tmp_path / "missing.txt"), "-p", "summarize")

    assert actual == 2
    assert load_replay_messages(cfg.session_file) == []


def test_split_repl_attachments_apostrophe_does_not_drop_attachment(tmp_path):
    """An unbalanced quote (an apostrophe in ordinary prose) used to make shlex
    raise ValueError, and the old handler bailed out returning (line, []) —
    silently sending no file at all. The attachment must survive."""
    note = tmp_path / "notes.txt"
    note.write_text("x")
    prompt, attachments = attach.split_repl_attachments(f"summarize @{note} isn't it great")

    assert attachments == [str(note)]
    assert f"@{note}" not in prompt
    assert "isn't it great" in prompt
    assert "summarize" in prompt


def test_split_repl_attachments_uses_supplied_prefix(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'a b.png').write_text("x")
    assert attach.split_repl_attachments('isn\'t %"a b.png" @prose', prefix="%") == (
        "isn't  @prose", ["a b.png"],
    )


def test_split_repl_attachments_preserves_prose_byte_for_byte(tmp_path, monkeypatch):
    """Presence of an @attachment must not reflow the rest of the line — quotes
    and internal whitespace outside the removed @token span survive untouched."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'a.py').write_text("x")
    line = 'fix @a.py keep "exact   spacing" now'
    prompt, attachments = attach.split_repl_attachments(line)

    assert attachments == ["a.py"]
    assert "@a.py" not in prompt
    assert '"exact   spacing"' in prompt   # quotes not stripped
    assert "exact   spacing" in prompt     # internal run of spaces not collapsed
    assert "now" in prompt and "keep" in prompt


def test_split_repl_attachments_quoted_path_with_spaces_still_works(tmp_path, monkeypatch):
    """@"path with spaces.png" is documented (docs/user-guide.md) as the way to
    attach a file whose name contains spaces; the rewrite must keep parsing it."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'my file.png').write_text("x")
    prompt, attachments = attach.split_repl_attachments('look at @"my file.png" please')

    assert attachments == ["my file.png"]
    assert "please" in prompt
    assert "look at" in prompt
    assert "my file.png" not in prompt


def _room(tokens: int) -> context_window.AttachmentRoom:
    """A room of ``tokens`` for a message after an empty chat."""
    return context_window.AttachmentRoom(tokens, 0)


def _inlined(tmp_path, data: bytes, tokens: int, marker: str) -> bool:
    """Whether ``marker`` is inlined when a file of ``data`` is attached in a
    room of ``tokens``."""
    path = tmp_path / "sample.dat"
    path.write_bytes(data)
    return marker in attach.build_user_message("read", [str(path)], _cfg(tmp_path), room=_room(tokens))["content"]


def test_looks_text_accepts_utf8_split_at_read_boundary(tmp_path):
    """A valid-UTF8 sample whose trailing multibyte char is cut by a read
    must still classify as text; only genuinely invalid bytes read as binary."""
    full = ("x" * 16 + "€").encode("utf-8")   # € is 3 bytes: \xe2\x82\xac
    assert attach._looks_text(full[:-1]) and attach._looks_text(full[:-2])
    assert _inlined(tmp_path, full, 1000, "x" * 16 + "€") is True
    assert _inlined(tmp_path, b"qq\xffzz", 1000, "qq") is False  # invalid byte mid-content


def test_split_repl_attachments_bare_at_signs_are_prose():
    line = "WTF IS THAT @ ERROR, and @@ too"
    assert attach.split_repl_attachments(line) == (line, [])


def test_split_repl_attachments_backslash_escaped_space(tmp_path, monkeypatch):
    r"""`@a\ b.png` (tab-completed / drag-dropped) names `a b.png`, like shlex."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'a b.png').write_text("x")
    prompt, attachments = attach.split_repl_attachments(r"look @a\ b.png now")
    assert attachments == ["a b.png"]
    assert prompt == "look  now"


def test_split_repl_attachments_quoted_path_beside_prose_apostrophe(tmp_path, monkeypatch):
    """A prose apostrophe must not mangle a quoted @path elsewhere on the line."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'a b.png').write_text("x")
    prompt, attachments = attach.split_repl_attachments('isn\'t @"a b.png" great')
    assert attachments == ["a b.png"]
    assert prompt == "isn't  great"


def test_split_repl_attachments_apostrophe_keeps_escaped_and_plain_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'x y.txt').write_text("x")
    (tmp_path / 'z.md').write_text("x")
    prompt, attachments = attach.split_repl_attachments(r"don't @x\ y.txt or @z.md")
    assert attachments == ["x y.txt", "z.md"]
    assert prompt == "don't  or "


@pytest.mark.parametrize("line, prompt", [
    ("it's @a.png and isn't it", "it's  and isn't it"),
    ("don't read @a.png it isn't done", "don't read  it isn't done"),
    ('say "look at @a.png now" twice', 'say "look at  now" twice'),
    ("@'a b.png', then", ", then"),
    ('see @"a b.png".', "see ."),
    ('see "@a b.png" too', "see  too"),
])
def test_split_repl_attachments_takes_other_quotes_for_prose(tmp_path, monkeypatch, line, prompt):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.png").write_text("x")
    (tmp_path / "a b.png").write_text("x")
    kept, attachments = attach.split_repl_attachments(line)
    assert kept == prompt
    assert attachments == ["a b.png" if "b.png" in line else "a.png"]


def test_split_repl_attachments_open_quote_in_at_token_is_literal(tmp_path, monkeypatch):
    """An @token whose own quote never closes stays literal text, not a run to EOL."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "it's.txt").write_text("x")
    prompt, attachments = attach.split_repl_attachments("see @it's.txt here")
    assert attachments == ["it's.txt"]
    assert prompt == "see  here"


def test_looks_text_rejects_nul_past_first_4k(tmp_path):
    """The NUL check must cover the whole sample, not only its first 4096 bytes."""
    assert _inlined(tmp_path, b"a" * 5000 + b"\x00", 65536, "aaaa") is False


def test_split_repl_attachments_same_path_twice_attaches_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'a.png').write_text("x")
    prompt, attachments = attach.split_repl_attachments("diff @a.png and @a.png")
    assert attachments == ["a.png"]
    assert "@a.png" not in prompt


def test_image_suffix_without_image_bytes_is_text(tmp_path):
    """A `.png` holding text is not sent as image/png; it is inlined as text."""
    fake = tmp_path / "fake.png"
    fake.write_text("hello", encoding="utf-8")
    message = attach.build_user_message("look", [str(fake)], _cfg(tmp_path, vision=True))
    assert "media" not in message
    assert "hello" in message["content"]


def test_real_png_still_attaches_as_image(tmp_path):
    png = tmp_path / "shot.png"
    png.write_bytes(_TINY_PNG)
    message = attach.build_user_message(
        "look", [str(png)], _cfg(tmp_path, vision=True), room=_room(0),
    )
    [part] = message["media"]
    assert part["mime"] == "image/png"
    assert media.load(part) == _TINY_PNG
    # The session keeps the reference; the model gets the bytes, every turn.
    [user] = history_record.history_to_ai_messages("", [message], vision=True)
    assert user.parts[-1].media_type == "image/png"
    assert user.parts[-1].data == _TINY_PNG
    assert _TINY_PNG not in json.dumps(message).encode()


def test_oversized_image_is_sent_fitted_and_says_so(tmp_path):
    """An image over 2000 px is attached scaled to fit 2000 x 2000, its aspect
    kept; the text says so, and the file on disk is unchanged."""
    from PIL import Image

    png = tmp_path / "wide.png"
    Image.new("RGB", (4000, 500), (200, 30, 30)).save(png)
    original = png.read_bytes()
    message = attach.build_user_message("look", [str(png)], _cfg(tmp_path, vision=True))
    [part] = message["media"]
    with Image.open(io.BytesIO(media.load(part))) as sent:
        assert sent.size == (2000, 250)
    note = message["content"].replace(str(png), "")
    assert all(size in note for size in ("4000", "500", "2000", "250"))
    assert png.read_bytes() == original


def test_truncated_text_attachment_does_not_end_in_a_replacement_char(tmp_path):
    note = tmp_path / "long.txt"
    note.write_bytes(b"x" + ("é" * 50000).encode("utf-8"))  # odd offset: the cap lands mid-character
    text = attach.build_user_message("read", [str(note)], _cfg(tmp_path), room=_room(16384))["content"]
    assert "é" * 100 in text and "é" * 50000 not in text
    assert "\ufffd" not in text


def test_split_repl_attachments_keeps_bare_mention_as_text(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes").write_text("x")
    line = "tell @all hi, see @notes, @a.png, and @pytest.mark.parametrize(command, [1])"
    prompt, attachments = attach.split_repl_attachments(line)
    # Only the file that exists is taken out, its comma left; every other @ word stays as typed.
    assert attachments == ["notes"]
    assert prompt == line.replace("@notes", "")
    # A missing word that reads as a path is said on stderr; prose and code are not.
    captured = capsys.readouterr()
    said = captured.out + captured.err
    assert msgs.ATTACHMENT_LEFT_AS_TEXT.words(word="@a.png") in said and "@all" not in said and "pytest" not in said


def test_repl_missing_attachment_becomes_note(tmp_path):
    message = attach.build_user_message("look", ["gone.png"], _cfg(tmp_path), cwd=tmp_path, missing_ok=True)
    assert "look" in message["content"] and "gone.png" in message["content"]


def test_at_directory_becomes_a_reference_not_an_error(tmp_path):
    (tmp_path / "proj").mkdir()
    message = attach.build_user_message("look in please", ["proj"], _cfg(tmp_path), cwd=tmp_path)
    assert "look in please" in message["content"] and str(tmp_path / "proj") in message["content"]


def test_copy_puts_the_answer_n_back_on_the_clipboard(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    for message in ({"role": "user", "content": "q"}, {"role": "assistant", "content": "first answer"},
                    {"role": "assistant", "content": [{"type": "text", "text": "a long line\nsecond"}]}):
        append_message(cfg.session_file, message)
    clipboard = tmp_path / "clipboard"
    copy = tmp_path / "copy.sh"
    copy.write_text(f"cat >> {clipboard}\nprintf '<end>' >> {clipboard}\n", encoding="utf-8")

    run_async(monkeypatch, cfg, [f"/set COPY_COMMAND sh {copy}", "/copy", "/copy 2"])

    assert clipboard.read_bytes() == b"a long line\nsecond\n<end>first answer\n<end>"


def test_view_opens_the_answer_n_back_in_the_editor_with_the_screen_suspended(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    for role, content in (("assistant", "first answer"), ("user", "not an answer"),
                          ("assistant", [{"type": "text", "text": "\n# Last\nanswer\n\n"}]),
                          ("assistant", "  ")):
        append_message(cfg.session_file, {"role": role, "content": content})
    turns = record_turns(monkeypatch)
    apps = []
    calls = queue.Queue()

    def build_screen(**kwargs):
        app, scrollback = screen.build_app(**kwargs)
        apps.append(app)
        return app, scrollback

    def editor(argv):
        # The real screen's editor runs here, on the terminal it hands over.
        file = Path(argv[-1])
        app = apps[0]
        calls.put((argv[:-1], file, file.read_text(encoding="utf-8"), get_app() is app, app._running_in_terminal))
        file.write_text("not sent", encoding="utf-8")
        return 0

    monkeypatch.setattr(screen.subprocess, "call", editor)
    suspending_loops = []
    run_in_terminal = screen.run_in_terminal

    def suspending(func, **kwargs):
        suspending_loops.append(asyncio.get_running_loop())
        return run_in_terminal(func, **kwargs)

    monkeypatch.setattr(screen, "run_in_terminal", suspending)

    async def until(holds, what):
        async def polled():
            while not holds():
                await asyncio.sleep(0.01)

        await within(polled(), what)

    async def main():
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            state, prompt_spec = repl_state(cfg)
            running = asyncio.ensure_future(repl.Repl(cfg, state, prompt_spec).run(build_screen))
            await until(lambda: apps and apps[0].is_running, "the screen to start")
            app = apps[0]

            async def enter(line):
                # Keys read together with Enter would join the line it sends.
                pipe.send_text(line)
                await until(lambda: app.current_buffer.text == line, f"{line!r} typed")
                pipe.send_text("\r")
                await until(lambda: app.current_buffer.text == "", f"{line!r} sent")

            await enter('/set EDITOR_PROGRAM sh "two words"')
            for line, expected in (("/view", "# Last\nanswer\n"), ("/view 2", "first answer\n")):
                await enter(line)
                argv, file, text, current, suspended = await asyncio.to_thread(calls.get, timeout=WAIT_TIMEOUT)
                assert current and suspended
                assert argv == ["sh", "two words"]
                assert file.parent == paths.tmp_dir() and file.suffix == ".md"
                assert text == expected
                await until(lambda: not file.exists() and not app._running_in_terminal,
                            "the screen back and the viewed file removed")
            await enter("exit")
            await within(running, "the screen to close")
            assert suspending_loops == [asyncio.get_running_loop()] * 2
            return state

    state = owning_loop.run_owning_loop(main())

    assert turns == []
    assert not any("not sent" in str(m.get("content")) for m in state.messages)
    assert "not sent" not in cfg.session_file.read_text(encoding="utf-8")


def test_view_requires_a_screen(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(msgs, "say", lambda message, **fields: seen.append(message))
    assert repl_commands.handle_command("/view", ReplState(), _cfg(tmp_path))
    assert seen == [msgs.VIEW_NEEDS_SCREEN]


def test_the_files_of_one_message_share_its_room(tmp_path):

    (tmp_path / "a.txt").write_text("A" * 4000)
    (tmp_path / "b.txt").write_text("B" * 4000)
    message = attach.build_user_message("read", ["a.txt", "b.txt"], _cfg(tmp_path), cwd=tmp_path, room=_room(1500))
    content = message["content"]
    assert "A" * 4000 in content
    assert "B" * 1000 in content and "B" * 4000 not in content
    assert context_budget.estimate_message_tokens(message) <= 1500


def test_a_text_file_far_past_64k_goes_whole_when_it_fits(tmp_path):
    big = tmp_path / "big.log"
    big.write_bytes(b"A" * 300_000)
    content = attach.build_user_message("read", ["big.log"], _cfg(tmp_path), cwd=tmp_path, room=_room(200_000))["content"]
    assert "A" * 300_000 in content


def test_a_big_binary_file_is_a_descriptor_and_not_read(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\x00" * 5_000_000)
    content = attach.build_user_message("read", ["blob.bin"], _cfg(tmp_path), cwd=tmp_path, room=_room(200))["content"]
    assert "blob.bin" in content and "\x00" not in content


def test_the_room_is_what_the_request_holds_after_the_chat(tmp_path):
    cfg = replace(_cfg(tmp_path), max_output_tokens=0, settings={
        "CONTEXT_SIZE": 100_000, "COMPACTION_START_AT": 0.5, "COMPACTION_HEADROOM_TOKENS": 0,
        "COMPACTION_CHARS_PER_TOKEN": 4.0,
    })
    fresh = context_window.attachment_room(cfg)
    assert (fresh.limit, fresh.used, fresh.tokens) == (100_000, 0, 100_000)
    # Past COMPACTION_START_AT the chat still has the rest of the window.
    history = [{"role": "user", "content": "h" * 300_000}]
    room = context_window.attachment_room(cfg, "", history)
    assert room.used > 75_000 and room.tokens == 100_000 - room.used
    full = [{"role": "user", "content": "h" * 400_000}]
    assert context_window.attachment_room(cfg, "", full).tokens == 0


def test_a_cut_attachment_is_named_to_the_operator(tmp_path, monkeypatch):
    warned = []
    monkeypatch.setattr(attach.msgs, "warn", lambda message, **fields: warned.append((message, fields)))
    assert _inlined(tmp_path, b"a" * 400, 120, "a" * 100)
    [(message, fields)] = warned
    assert message is attach.msgs.ATTACHMENT_TRUNCATED
    assert fields["path"] == str(tmp_path / "sample.dat") and fields["size"] == 400
    assert 100 <= fields["kept"] < 400
    assert fields["need"] > fields["left"] and (fields["used"], fields["limit"]) == (0, 120)
