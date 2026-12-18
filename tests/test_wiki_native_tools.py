from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tracemalloc
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from js.capped_process import truncation_marker
from js.toolkit import ToolContext, fs, wiki as wiki_module
from js.toolkit.core import call_tool
from js.toolkit.descriptions import load_description
from js.toolkit.wiki import convert as wiki_convert_module, helpers as wiki_helpers_module
from js.toolkit.wiki.convert import wiki_convert
from js.toolkit.wiki.ops import wiki_finish_ingest
from js.toolkit.wiki.pages import wiki_write


def _ctx(tmp_path: Path, max_bytes: int = 4096, **fields) -> ToolContext:
    return ToolContext(cwd=tmp_path, max_tool_result_bytes=max_bytes, **fields)


def _vault(tmp_path: Path) -> Path:
    vault = tmp_path / "wiki-test"
    vault.mkdir()
    return vault


def _git_init(path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "test"], check=True)


def test_wiki_write_override_dedup_reachable_through_declared_tool_schema(tmp_path):
    """override_dedup must be usable through the wiki_write Tool's DECLARED
    schema (params dict, what a schema-enforcing provider validates against
    with additionalProperties:false) — not just as a raw Python kwarg."""
    vault = _vault(tmp_path)
    context = _ctx(tmp_path)
    tool = next(t for t in wiki_module.tools() if t.name == "wiki_write")
    assert "override_dedup" in tool.params

    call_tool(
        tool,
        {
            "vault": str(vault),
            "kind": "entity",
            "body": "Existing shared page",
            "slug": "dayton-dcs165-4",
            "title": "Dayton DCS165-4",
        },
        context,
    )
    blocked = call_tool(
        tool,
        {
            "vault": str(vault),
            "kind": "entity",
            "body": "Duplicate-looking sibling",
            "slug": "dayton-dcs165-4-specs",
            "title": "Dayton DCS165-4 Specs",
        },
        context,
    )
    overridden = call_tool(
        tool,
        {
            "vault": str(vault),
            "kind": "entity",
            "body": "Actually distinct despite the overlap",
            "slug": "dayton-dcs165-4-specs",
            "title": "Dayton DCS165-4 Specs",
            "override_dedup": True,
        },
        context,
    )

    assert blocked.startswith("NEAR-MATCH:")
    assert "(type: entity)" in overridden
    assert (vault / "entities" / "dayton-dcs165-4-specs.md").exists()


def test_wiki_write_frontmatter_overwrite_guard_and_upsert(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path, file_require_read=True)

    first = wiki_write(
        str(vault),
        "concept",
        "Initial body",
        slug="Chain of Draft Prompting",
        title="Chain of Draft",
        tags="reasoning, prompts",
        confidence="medium",
        source_count=2,
        context=context,
    )
    page = vault / "concepts" / "chain-of-draft-prompting.md"
    before = page.read_text(encoding="utf-8")

    blocked = wiki_write(
        str(vault),
        "concept",
        "Clobber body",
        slug="Chain of Draft Prompting",
        title="Chain of Draft",
        context=context,
    )
    after_blocked = page.read_text(encoding="utf-8")
    fs.fs_read(str(page), context=context)
    upserted = wiki_write(
        str(vault),
        "concept",
        "Merged body",
        slug="Chain of Draft Prompting",
        title="Chain of Draft",
        confidence="high",
        source_count=3,
        overwrite=True,
        context=context,
    )
    after_upsert = page.read_text(encoding="utf-8")

    assert "(type: concept)" in first
    assert page.exists()
    assert "type: concept" in before
    assert 'tags: ["wiki/concept", "reasoning", "prompts"]' in before
    assert 'confidence: "medium"' in before
    assert "source_count: 2" in before
    assert "# Chain of Draft" in before
    assert "Initial body" in before
    assert blocked.startswith("EXISTS:")
    assert after_blocked == before
    assert wiki_write(str(vault), "concept", "unsafe", slug="Chain of Draft Prompting", overwrite=True,
                      context=_ctx(tmp_path, file_require_read=True)).startswith("ERROR")
    assert "(type: concept)" in upserted
    assert 'confidence: "high"' in after_upsert
    assert "source_count: 3" in after_upsert
    assert "Merged body" in after_upsert
    assert "Initial body" not in after_upsert


def test_wiki_write_sanitizes_boolean_metadata_inputs(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path)

    actual = wiki_write(
        str(vault),
        "concept",
        True,
        slug="Boolean Tags",
        tags=True,
        confidence=True,
        source_count=True,
        context=context,
    )

    page = vault / "concepts" / "boolean-tags.md"
    content = page.read_text(encoding="utf-8")

    assert actual.startswith("wrote ")
    assert 'tags: ["wiki/concept"]' in content
    assert "source_count: 1" in content
    assert "True" not in content


def test_wiki_write_overwrite_can_be_undone(tmp_path):
    vault = _vault(tmp_path)
    page = vault / "sources" / "article.md"
    page.parent.mkdir()
    original = b"# Article\n\nOriginal research notes.\n"
    page.write_bytes(original)
    context = _ctx(tmp_path)
    fs.fs_read(file_path=str(page), context=context)

    written = wiki_write(str(vault), "source", "Merged notes", slug="article",
                         overwrite=True, context=context)
    assert not written.startswith("ERROR"), written
    assert page.read_bytes() != original
    fs.undo(str(page), context=context)

    assert page.read_bytes() == original


def test_wiki_write_near_match_guard_for_shared_entity_and_concept_pages(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path)
    wiki_write(
        str(vault),
        "entity",
        "Existing shared page",
        slug="dayton-dcs165-4",
        title="Dayton DCS165-4",
        context=context,
    )

    blocked = wiki_write(
        str(vault),
        "entity",
        "Duplicate-looking sibling",
        slug="dayton-dcs165-4-specs",
        title="Dayton DCS165-4 Specs",
        context=context,
    )
    overridden = wiki_write(
        str(vault),
        "entity",
        "Actually distinct despite the overlap",
        slug="dayton-dcs165-4-specs",
        title="Dayton DCS165-4 Specs",
        override_dedup=True,
        context=context,
    )

    assert blocked.startswith("NEAR-MATCH:")
    assert "dayton-dcs165-4.md" in blocked
    assert "UPSERT into IT" in blocked
    assert "(type: entity)" in overridden
    assert (vault / "entities" / "dayton-dcs165-4-specs.md").exists()


def test_wiki_finish_ingest_archives_logs_and_rejects_traversal(tmp_path):
    vault = _vault(tmp_path)
    (vault / "PURPOSE.md").write_text("purpose\n")
    (vault / "inbox").mkdir()
    (vault / "inbox" / "unit.md").write_text("raw\n")

    result = wiki_finish_ingest(str(vault), "unit.md", "Unit", "one source", context=_ctx(tmp_path))

    assert "archived:" in result
    assert not (vault / "inbox" / "unit.md").exists()
    assert (vault / "Clippings" / "unit.md").read_text() == "raw\n"
    assert "one source" in (vault / "log.md").read_text()
    assert wiki_finish_ingest(str(vault), "../escape", "Bad", context=_ctx(tmp_path)).startswith("ERROR")


def test_wiki_finish_ingest_commits_in_a_git_worktree(tmp_path):
    """A worktree vault carries `.git` as a file, not a directory."""
    main = tmp_path / "main"
    main.mkdir()
    _git_init(main)
    (main / "seed.txt").write_text("seed\n")
    subprocess.run(["git", "-C", str(main), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(main), "commit", "-qm", "seed"], check=True)

    vault = tmp_path / "worktree"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(vault)], check=True)
    assert (vault / ".git").is_file()
    (vault / "PURPOSE.md").write_text("purpose\n")
    (vault / "inbox" / "u1").mkdir(parents=True)
    (vault / "inbox" / "u1" / "f.txt").write_text("x\n")

    result = wiki_finish_ingest(str(vault), "u1", "Worktree Unit", context=_ctx(tmp_path))

    assert "git: committed " in result


def test_wiki_finish_ingest_refuses_to_commit_into_an_ancestor_repository(tmp_path):
    outer = tmp_path / "outer"
    vault = outer / "vault"
    (vault / "inbox" / "u1").mkdir(parents=True)
    _git_init(outer)
    (vault / "PURPOSE.md").write_text("purpose\n")
    (vault / "inbox" / "u1" / "f.txt").write_text("x\n")
    # A broken `.git` inside the vault makes git's discovery walk up to `outer`.
    (vault / ".git").mkdir()

    result = wiki_finish_ingest(str(vault), "u1", "Leaked Unit", context=_ctx(tmp_path))

    assert "not the root of a git work tree" in result
    log = subprocess.run(
        ["git", "-C", str(outer), "log", "--oneline"], capture_output=True, text=True
    )
    assert log.stdout.strip() == ""


def test_wiki_finish_ingest_reports_a_failed_commit_as_an_error(tmp_path):
    from js.tool_errors import ToolErrorTracker

    vault = _vault(tmp_path)
    _git_init(vault)
    (vault / "PURPOSE.md").write_text("purpose\n")
    (vault / "inbox" / "u1").mkdir(parents=True)
    (vault / "inbox" / "u1" / "f.txt").write_text("x\n")
    # A stale index lock fails `git add` while the repository itself stays valid.
    (vault / ".git" / "index.lock").write_text("")

    result = wiki_finish_ingest(str(vault), "u1", "Mixed", context=_ctx(tmp_path))

    # ToolErrorTracker.record is where the runtime decides a result is an error.
    tracker = ToolErrorTracker()
    tracker.record("wiki_finish_ingest", result)
    assert "wiki_finish_ingest" in tracker.errors
    assert "archived:" in result


def test_wiki_convert_reads_text_and_structured_files_and_copies_media(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    note = tmp_path / "note.md"
    data = tmp_path / "data.json"
    image = tmp_path / "photo.png"
    note.write_text("plain text\n", encoding="utf-8")
    data.write_text("\n".join(f'{{"line": {i}}}' for i in range(45)), encoding="utf-8")
    image.write_bytes(b"fake-png-bytes")
    run_calls: list[list[str]] = []

    def run_stub(cmd, context):
        run_calls.append(cmd)
        return 0, "ocr words\n", ""

    monkeypatch.setattr(wiki_convert_module, "run", run_stub)

    text_actual = wiki_convert(str(note), context=_ctx(tmp_path))
    structured_actual = wiki_convert(str(data), context=_ctx(tmp_path, max_bytes=2048))
    image_actual = wiki_convert(str(image), vault=str(vault), context=_ctx(tmp_path))

    assert text_actual == "plain text\n"
    assert '{"line": 0}' in structured_actual
    assert '{"line": 44}' in structured_actual
    assert "lines total" not in structured_actual
    assert image_actual == "MEDIA image. embed: ![[photo.png]]\n--- OCR (tesseract) ---\nocr words"
    assert (vault / "assets" / "photo.png").read_bytes() == b"fake-png-bytes"
    assert run_calls == [["tesseract", str(image), "stdout"]]


def test_wiki_convert_copies_into_a_vault_discovered_from_purpose_md(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    (vault / "PURPOSE.md").write_text("purpose\n")
    image = vault / "inbox" / "shot.png"
    image.parent.mkdir()
    image.write_bytes(b"fake-png-bytes")
    monkeypatch.setattr(wiki_convert_module, "run", lambda cmd, context: (0, "", ""))

    result = wiki_convert(str(image), context=_ctx(tmp_path))

    assert result.startswith("MEDIA image. embed: ![[shot.png]]")
    assert (vault / "assets" / "shot.png").read_bytes() == b"fake-png-bytes"


def test_wiki_convert_reports_ocr_unavailable_instead_of_a_bare_embed(tmp_path, monkeypatch):
    image = tmp_path / "shot.png"
    image.write_bytes(b"fake-png-bytes")
    monkeypatch.setattr(
        wiki_convert_module, "run", lambda cmd, context: (127, "", "command not found: tesseract")
    )

    result = wiki_convert(str(image), context=_ctx(tmp_path))

    assert result.startswith("MEDIA image.")
    assert "OCR unavailable" in result
    assert "tesseract" in result
    assert not (tmp_path / "assets").exists()


def test_wiki_convert_description_names_formats_and_discloses_copy_and_ocr(tmp_path):
    description = load_description("wiki_convert")

    first_line = description.split("\n", 1)[0]
    assert "PDF" in first_line
    assert "image" in first_line
    assert "PURPOSE.md" in description
    assert "tesseract" in description


def test_wiki_convert_reads_a_long_jsonl_file_in_full(tmp_path):
    dump = tmp_path / "dump.jsonl"
    dump.write_text("".join(f'{{"i": {i}}}\n' for i in range(100)), encoding="utf-8")

    result = wiki_convert(str(dump), context=_ctx(tmp_path, max_bytes=100_000))

    assert '{"i": 0}' in result
    assert '{"i": 99}' in result
    assert "lines total" not in result


def test_wiki_convert_uses_soffice_for_docx_when_pandoc_is_absent(tmp_path, monkeypatch):
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK\x03\x04 stub")
    calls: list[list[str]] = []

    def run_stub(cmd, context):
        calls.append(cmd)
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        (outdir / "notes.txt").write_text("converted docx\n", encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(
        wiki_convert_module,
        "_which",
        lambda name: "/usr/bin/soffice" if name == "soffice" else None,
    )
    monkeypatch.setattr(wiki_convert_module, "run", run_stub)

    actual = wiki_convert(str(doc), context=_ctx(tmp_path))

    assert actual == "converted docx\n"
    assert calls[0][0] == "soffice"


def test_wiki_convert_prefers_pandoc_when_both_converters_are_installed(tmp_path, monkeypatch):
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK\x03\x04 stub")
    calls: list[list[str]] = []

    def run_stub(cmd, context):
        calls.append(cmd)
        return 0, "# converted\n", ""

    monkeypatch.setattr(wiki_convert_module, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(wiki_convert_module, "run", run_stub)

    actual = wiki_convert(str(doc), context=_ctx(tmp_path))

    assert actual == "# converted\n"
    assert calls[0][0] == "pandoc"


def test_wiki_convert_names_the_missing_converters(tmp_path, monkeypatch):
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK\x03\x04 stub")
    monkeypatch.setattr(wiki_convert_module, "_which", lambda name: None)
    monkeypatch.setattr(wiki_convert_module, "run", lambda cmd, context: (127, "", "command not found"))

    actual = wiki_convert(str(doc), context=_ctx(tmp_path))

    assert actual.startswith("ERROR")
    assert "pandoc" in actual
    assert "soffice" in actual


def test_wiki_convert_exports_every_sheet_of_a_spreadsheet(tmp_path, monkeypatch):
    """A multi-sheet workbook must not come back as only its first sheet."""
    sheet = tmp_path / "book.xlsx"
    sheet.write_bytes(b"PK\x03\x04 stub")
    calls: list[list[str]] = []

    def run_stub(cmd, context):
        calls.append(cmd)
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        written = {"First": "a,b\n1,2\n", "Second": "c,d\n3,4\n", "A -> B": "e,f\n5,6\n"}
        log = []
        for name, text in written.items():
            path = outdir / f"book-{name}.csv"
            path.write_text(text, encoding="utf-8")
            log.append(f"Writing sheet {name} -> {path}")
        return 0, "\n".join(log) + "\n", ""

    monkeypatch.setattr(
        wiki_convert_module,
        "_which",
        lambda name: "/usr/bin/soffice" if name == "soffice" else None,
    )
    monkeypatch.setattr(wiki_convert_module, "run", run_stub)

    actual = wiki_convert(str(sheet), context=_ctx(tmp_path))

    assert "1,2" in actual
    assert "3,4" in actual
    # A sheet named "A -> B" is lost if the stdout log is split on the arrow.
    assert "5,6" in actual
    # The CSV filter must ask for every sheet (the trailing -1), not just the first.
    filter_option = calls[0][calls[0].index("--convert-to") + 1]
    assert filter_option.startswith("csv:")
    assert filter_option.endswith(",-1")


def test_wiki_convert_marks_text_that_hits_the_cap(tmp_path):
    big = tmp_path / "big.txt"
    big.write_text("A" * 50_000, encoding="utf-8")

    result = wiki_convert(str(big), context=_ctx(tmp_path, max_bytes=1000))

    assert "truncated" in result
    assert len(result.encode("utf-8")) <= 1000


def test_wiki_convert_fallback_tests_file_description_not_the_path(tmp_path, monkeypatch):
    """`file` prints '<path>: <desc>'. A binary living under a path containing
    "text" (e.g. .../context/...) must classify off the description, not the path."""
    sub = tmp_path / "context"
    sub.mkdir()
    blob = sub / "thing.bin"
    blob.write_bytes(b"\x00\x01\x02BOOT")

    def run_stub(cmd, context):
        return 0, f"{cmd[-1]}: DOS/MBR boot sector", ""

    monkeypatch.setattr(wiki_convert_module, "run", run_stub)

    actual = wiki_convert(str(blob), context=_ctx(tmp_path))
    assert actual.startswith("UNREADABLE/binary:")


def test_wiki_convert_soffice_failure_does_not_return_stale_tmp_output(tmp_path, monkeypatch):
    """soffice writes /tmp/<stem>.txt; on a failed conversion a stale same-stem file
    from a prior run must not be returned as this file's content."""
    from pathlib import Path as _P

    doc = tmp_path / "zzstalestem98765.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0garbage-ole")   # bogus .doc
    stale = _P("/tmp") / "zzstalestem98765.txt"
    stale.write_text("STALECONTENT", encoding="utf-8")

    def run_stub(cmd, context):
        return 1, "", "source file could not be loaded"   # soffice fails, writes nothing

    monkeypatch.setattr(
        wiki_convert_module, "_which", lambda name: f"/usr/bin/{name}" if name == "soffice" else None
    )
    monkeypatch.setattr(wiki_convert_module, "run", run_stub)
    try:
        actual = wiki_convert(str(doc), context=_ctx(tmp_path))
        assert "STALECONTENT" not in actual
        assert actual.startswith("ERROR soffice:")
    finally:
        stale.unlink(missing_ok=True)


def test_wiki_convert_reports_a_missing_vault_instead_of_raising(tmp_path):
    image = tmp_path / "page-1.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")

    result = wiki_convert(
        str(image), vault=str(tmp_path / "missing" / "vault"), context=_ctx(tmp_path)
    )

    assert result.startswith("ERROR:")
    assert "missing" in result


def test_wiki_convert_reports_an_asset_name_collision(tmp_path):
    vault = _vault(tmp_path)
    (vault / "assets").mkdir()
    (vault / "assets" / "page-1.png").write_bytes(b"already here")
    source = tmp_path / "page-1.png"
    source.write_bytes(b"different bytes")

    result = wiki_convert(str(source), vault=str(vault), context=_ctx(tmp_path))

    assert result.startswith("ERROR:")
    assert "page-1.png" in result


def test_wiki_finish_ingest_reports_clippings_as_a_file(tmp_path):
    vault = _vault(tmp_path)
    (vault / "PURPOSE.md").write_text("purpose\n")
    (vault / "inbox" / "u1").mkdir(parents=True)
    (vault / "inbox" / "u1" / "f.txt").write_text("x\n")
    (vault / "Clippings").write_text("not a directory\n")

    result = wiki_finish_ingest(str(vault), "u1", "Unit", context=_ctx(tmp_path))

    assert result.startswith("ERROR:")
    assert "Clippings" in result


def test_wiki_write_rejects_a_blank_or_dot_vault(tmp_path):
    context = _ctx(tmp_path)

    blank = wiki_write("", "concept", "hello", slug="x", context=context)
    dot = wiki_write(".", "concept", "hello", slug="x", context=context)

    assert blank.startswith("ERROR:")
    assert dot.startswith("ERROR:")
    assert not (tmp_path / "concepts").exists()
    assert not (tmp_path / ".wiki.lock").exists()


def test_wiki_write_accepts_an_absolute_vault_that_is_the_working_directory(tmp_path):
    # An explicit path is deliberate even when it resolves to the cwd, unlike a
    # blank or "." vault, so it is written rather than refused.
    written = wiki_write(str(tmp_path), "concept", "hello", slug="x", context=_ctx(tmp_path))

    assert written.startswith("wrote ")
    assert (tmp_path / "concepts" / "x.md").exists()


def test_wiki_upsert_rejects_a_page_changed_since_read(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path, file_require_read=True)
    wiki_write(str(vault), "concept", "initial", slug="shared", context=context)
    page = vault / "concepts" / "shared.md"
    fs.fs_read(str(page), context=context)
    updated = page.read_text() + "\nAnother worker's evidence.\n"
    page.write_text(updated)

    result = wiki_write(str(vault), "concept", "stale merge", slug="shared",
                        overwrite=True, context=context)

    assert page.read_text() == updated
    assert result.startswith("ERROR:")


def test_wiki_upsert_follows_this_contexts_own_upsert(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path)
    wiki_write(str(vault), "concept", "initial", slug="shared", context=context)
    page = vault / "concepts" / "shared.md"
    fs.fs_read(str(page), context=context)
    wiki_write(str(vault), "concept", "first source", slug="shared", source_count=2,
               overwrite=True, context=context)

    result = wiki_write(str(vault), "concept", "second source", slug="shared", source_count=3,
                        overwrite=True, context=context)

    assert result.startswith("overwrote"), result
    assert "second source" in page.read_text()


def test_upsert_of_a_missing_slug_still_checks_for_duplicates(tmp_path):
    vault = _vault(tmp_path)
    context = _ctx(tmp_path)
    wiki_write(str(vault), "concept", "canonical", slug="chain-of-draft", context=context)

    result = wiki_write(str(vault), "concept", "duplicate", slug="chain-of-draft-prompting",
                        overwrite=True, context=context)

    assert not (vault / "concepts" / "chain-of-draft-prompting.md").exists()
    assert result.startswith("NEAR-MATCH:")


@pytest.mark.parametrize("suffix", [".pdf", ".docx"])
def test_external_conversion_discloses_truncation_within_the_byte_cap(tmp_path, monkeypatch, suffix):
    document = tmp_path / f"document{suffix}"
    document.write_bytes(b"document fixture")
    cap = 1025

    def run(argv, **kwargs):
        return SimpleNamespace(returncode=0, stdout=("é" * 4000).encode(), stderr=b"",
                               stdout_truncated=False, stderr_truncated=False)

    monkeypatch.setattr(wiki_helpers_module, "run_capped", run)
    monkeypatch.setattr(wiki_convert_module, "_which", lambda binary: f"/usr/bin/{binary}")

    result = wiki_convert(str(document), context=_ctx(tmp_path, max_bytes=cap))

    assert len(result.encode()) <= cap
    assert truncation_marker(cap, "TOOL_RESULT_MAX") in result


@pytest.mark.skipif(shutil.which("file") is None, reason="file is not installed")
@pytest.mark.parametrize("filename", ["payload:text.bin", "payload:\ntext.bin"])
def test_binary_classification_ignores_colons_in_the_filename(tmp_path, filename):
    document = tmp_path / filename
    document.write_bytes(b"\x00\x01\x02\x03" * 100)

    result = wiki_convert(str(document), context=_ctx(tmp_path))

    assert result.startswith("UNREADABLE/binary:")


def test_existing_media_comparison_uses_bounded_memory(tmp_path):
    vault = _vault(tmp_path)
    source = tmp_path / "large.mp4"
    source.write_bytes(b"v" * (4 * 1024 * 1024))
    assets = vault / "assets"
    assets.mkdir()
    destination = assets / source.name
    shutil.copyfile(source, destination)
    tracemalloc.start()
    try:
        result = wiki_helpers_module.copy_to_assets(source, vault, _ctx(tmp_path))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result == destination
    assert peak < 1_000_000


def test_failed_upsert_preserves_the_complete_existing_page(tmp_path, monkeypatch):
    vault = _vault(tmp_path)
    page = vault / "sources" / "article.md"
    page.parent.mkdir()
    original = b"# Article\n\nOriginal research notes.\n"
    page.write_bytes(original)
    context = _ctx(tmp_path)
    fs.fs_read(str(page), context=context)
    real_open = Path.open

    @contextmanager
    def open_path(path, mode="r", *args, **kwargs):
        with real_open(path, mode, *args, **kwargs) as stream:
            if path.parent == page.parent and mode in ("wb", "xb"):
                def write(data):
                    stream.write(data[:16])
                    stream.flush()
                    raise OSError("disk full")

                yield SimpleNamespace(write=write)
            else:
                yield stream

    monkeypatch.setattr(Path, "open", open_path)

    result = wiki_write(str(vault), "source", "Merged evidence", slug="article",
                        overwrite=True, context=context)

    assert result.startswith("ERROR:")
    assert page.read_bytes() == original
    assert list(page.parent.iterdir()) == [page]


@pytest.mark.parametrize("suffix", [".txt", ".xlsx"])
def test_file_conversion_reads_only_a_bounded_prefix(tmp_path, monkeypatch, suffix):
    document = tmp_path / f"large{suffix}"
    document.write_bytes(b"x" * (4 * 1024 * 1024))

    def run(cmd, context):
        outdir = Path(cmd[cmd.index("--outdir") + 1])
        for name in ("First", "Second"):
            os.link(document, outdir / f"large-{name}.csv")
        return 0, "", ""

    monkeypatch.setattr(wiki_convert_module, "_which", lambda name: name if name == "soffice" else None)
    monkeypatch.setattr(wiki_convert_module, "run", run)
    tracemalloc.start()
    try:
        result = wiki_convert(str(document), context=_ctx(tmp_path, max_bytes=1024))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert "x" * 100 in result
    assert len(result.encode()) <= 1024
    assert truncation_marker(1024, "TOOL_RESULT_MAX") in result
    assert peak < 1_000_000


def test_converter_capture_retains_bounded_memory_while_draining_both_streams(tmp_path):
    script = (
        "import os\n"
        "for _ in range(64):\n"
        "    os.write(1, b'x' * 65536)\n"
        "    os.write(2, b'y' * 65536)\n"
    )
    tracemalloc.start()
    try:
        rc, out, err = wiki_helpers_module.run(
            [sys.executable, "-c", script], _ctx(tmp_path, max_bytes=1024), timeout=10,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert rc == 0
    assert out.startswith("x") and err.startswith("y")
    assert len(out.encode()) <= 1024 and len(err.encode()) <= 1024
    assert peak < 1_000_000
