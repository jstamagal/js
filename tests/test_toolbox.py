"""The toolbox: saved tools on disk, their revisions, layers and the save-time lint."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from js import paths
from js.toolkit import ToolContext, kernel, results, toolbox as tbmod, toolbox_source

needs_kernel = pytest.mark.skipif(bool(kernel.missing()), reason="IPython is not installed")


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    """A ToolContext whose toolbox writes into tmp_path, never the real config dir."""
    work = tmp_path / "work"
    (work / ".git").mkdir(parents=True)
    monkeypatch.setattr(paths, "global_toolbox_dir", lambda: tmp_path / "config" / "toolbox")
    context = ToolContext(cwd=work)
    context.model = "test-model"
    context.kernel_wait_seconds = 30
    yield context
    if context.kernel is not None:
        context.kernel.end()


# A tool file's provenance header: one comment line holding a JSON object.
HEADER_PREFIX = "# js-toolbox: "


def header_line(meta: dict) -> str:
    return HEADER_PREFIX + json.dumps(meta, separators=(",", ":"), sort_keys=True)


def saved_header(path: Path) -> dict:
    [line] = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(HEADER_PREFIX)]
    return json.loads(line[len(HEADER_PREFIX):])


def save_global(cwd: Path, name: str, body: str, **options) -> str:
    """A save to the top of the home toolbox, where `layers(cwd)[0].directory` is."""
    return tbmod.write_revision(cwd, name, body, scope="global", **options)


def project_toolbox(cwd: Path) -> Path:
    """The project's own `.js/bin`, made: local saves now go there."""
    directory = Path(cwd) / ".js" / "bin"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def archived_revisions(record) -> list[int]:
    """The revisions of `record` kept in its directory's .history."""
    archived = (record.path.parent / ".history").glob(f"{record.name}.r*.py")
    return sorted(int(path.name.removeprefix(f"{record.name}.r").removesuffix(".py")) for path in archived)


def numbers(report: str, path: Path) -> set[str]:
    """The numbers `report` gives, those in the tool's own path left out."""
    return set(re.findall(r"\d+", report.replace(str(path), "")))


@pytest.mark.parametrize("definition", [
    "def sample():\n    return 1\n",
    "async def sample():\n    return 1\n",
    "class sample:\n    value = 1\n",
])
def test_history_source_fallback_keeps_decorators(definition):
    source = "@decorate\n" + definition
    payload = toolbox_source.export("sample", {"In": [source]})

    def decorate(target):
        target.decorated = True
        return target

    restored = {"decorate": decorate}
    exec(payload["source"], restored)
    assert restored["sample"].decorated is True


@pytest.mark.parametrize("bad_entry", ["oops", None, 7, ["nested"]])
def test_malformed_history_entries_preserve_listing_and_valid_revisions(ctx, bad_entry):
    cwd = Path(ctx.cwd)
    directory = tbmod.layers(cwd)[0].directory
    directory.mkdir(parents=True)
    valid = {"revision": 1, "model": "first", "date": "2026-01-01", "note": "original"}
    original = header_line({"revision": 2, "history": [bad_entry, valid]})
    original += "\n\ndef sample():\n    return 1\n"
    target = directory / "sample.py"
    target.write_text(original, encoding="utf-8")
    save_global(cwd, "other", "def other():\n    return 2\n", model="other-model")

    listing = tbmod.describe(cwd)
    assert tbmod.discover(cwd)["sample"].history == [valid]
    assert "sample" in listing and "2" in listing and "first" in listing
    assert "other" in listing
    assert "original" in tbmod.history_of(cwd, "sample")

    save_global(cwd, "sample", "def sample():\n    return 3\n", model="next")
    saved = saved_header(target)
    assert saved["revision"] == 3
    assert saved["history"][0] == valid
    assert [entry["model"] for entry in saved["history"]] == ["first", "next"]
    assert (directory / ".history" / "sample.r2.py").read_text(encoding="utf-8") == original


@pytest.mark.parametrize("model", [5, ["a"], {"x": 1}])
def test_non_string_history_models_do_not_break_listing_or_saving(ctx, model):
    cwd = Path(ctx.cwd)
    directory = tbmod.layers(cwd)[0].directory
    directory.mkdir(parents=True)
    history = [{"revision": 1, "model": model}]
    target = directory / "sample.py"
    target.write_text(header_line({"revision": 1, "history": history})
                      + "\n\ndef sample():\n    return 1\n", encoding="utf-8")

    assert "sample" in tbmod.describe(cwd)
    report = save_global(cwd, "sample", "def sample():\n    return 2\n", model="next")
    assert not report.startswith("ERROR") and "next" in report
    record = tbmod.discover(cwd)["sample"]
    assert record.revision == 2 and record.history[0] == history[0]
    assert "sample" in tbmod.describe(cwd) and "next" in tbmod.describe(cwd)


def test_save_writes_a_parseable_provenance_header_with_model_note_and_revision(ctx):
    save_global(Path(ctx.cwd), "adder", "def adder(a, b):\n    return a + b\n",
                         model="qwen", note="first cut")

    path = tbmod.layers(Path(ctx.cwd))[0].directory / "adder.py"
    header = saved_header(path)

    assert header["name"] == "adder"
    assert header["revision"] == 1
    assert header["history"] == [
        {"revision": 1, "model": "qwen", "date": time.strftime("%Y-%m-%d"),
         "note": "first cut"}
    ]
    assert "def adder(a, b):" in path.read_text(encoding="utf-8")


def test_second_save_bumps_the_revision_and_archives_the_previous_body(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder(a, b):\n    return a + b\n", model="qwen")
    report = save_global(cwd, "adder", "def adder(a, b):\n    return int(a) + int(b)\n",
                                  model="fable", note="coerce strings")

    directory = tbmod.layers(cwd)[0].directory
    archived = (directory / ".history" / "adder.r1.py").read_text(encoding="utf-8")
    current = (directory / "adder.py").read_text(encoding="utf-8")

    assert str(directory / "adder.py") in report and "2" in numbers(report, directory / "adder.py")
    assert "qwen" in report and "fable" in report
    assert "return a + b" in archived
    assert "return int(a) + int(b)" in current
    assert tbmod.discover(cwd)["adder"].revision == 2
    assert tbmod.discover(cwd)["adder"].authors == ["qwen", "fable"]


def test_recreating_deleted_tool_continues_above_archived_revisions(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder():\n    return 1\n")
    save_global(cwd, "adder", "def adder():\n    return 2\n")
    directory = tbmod.layers(cwd)[0].directory
    archive = directory / ".history" / "adder.r1.py"
    original = archive.read_bytes()
    (directory / "adder.py").unlink()

    save_global(cwd, "adder", "def adder():\n    return 3\n")
    assert tbmod.discover(cwd)["adder"].revision == 2
    save_global(cwd, "adder", "def adder():\n    return 4\n")
    assert archive.read_bytes() == original
    assert "return 3" in (directory / ".history" / "adder.r2.py").read_text()


def test_revision_exceeds_archived_max_even_with_lower_live_header(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder():\n    return 1\n")
    directory = tbmod.layers(cwd)[0].directory
    archive = directory / ".history" / "adder.r9.py"
    archive.parent.mkdir()
    archive.write_text("old revision nine")

    save_global(cwd, "adder", "def adder():\n    return 2\n")
    assert tbmod.discover(cwd)["adder"].revision == 10
    assert archive.read_text() == "old revision nine"


def test_revision_numbering_does_not_mix_global_and_project_archives(ctx):
    cwd = Path(ctx.cwd)
    project_dir = project_toolbox(cwd)
    for scope in ("global", "local"):
        tbmod.write_revision(cwd, "adder", "def adder():\n    return 1\n", scope=scope)
    global_dir = tbmod.layers(cwd)[0].directory
    archive = global_dir / ".history" / "adder.r9.py"
    archive.parent.mkdir()
    archive.write_text("global revision nine")

    tbmod.write_revision(cwd, "adder", "def adder():\n    return 2\n")
    assert saved_header(project_dir / "adder.py")["revision"] == 2
    assert archive.read_text() == "global revision nine"


def test_save_never_overwrites_an_existing_archive(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder():\n    return 1\n")
    directory = tbmod.layers(cwd)[0].directory
    target = directory / "adder.py"
    original = target.read_bytes()
    save_global(cwd, "adder", "def adder():\n    return 2\n")
    archive = directory / ".history" / "adder.r1.py"
    target.write_bytes(original.replace(b"return 1", b"return 99"))
    before = target.read_bytes()

    report = save_global(cwd, "adder", "def adder():\n    return 3\n")
    assert report.startswith("ERROR")
    assert archive.read_bytes() == original
    assert target.read_bytes() == before


def test_restore_writes_the_old_body_as_a_new_revision_so_history_only_grows(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder(a, b):\n    return a + b\n", model="qwen")
    save_global(cwd, "adder", "def adder(a, b):\n    return 0\n",
                         model="fable", note="broke it")

    report = tbmod.restore(cwd, "adder", 1, model="fable")

    record = tbmod.discover(cwd)["adder"]
    assert str(record.path) in report and "3" in numbers(report, record.path)
    assert record.revision == 3
    assert "return a + b" in record.path.read_text(encoding="utf-8")
    first, second, restored = [entry["note"] for entry in record.history]
    assert (first, second) == ("", "broke it") and "1" in restored
    assert archived_revisions(record) == [1, 2]


def test_history_reports_every_revision_and_what_can_be_restored(ctx):
    cwd = Path(ctx.cwd)
    save_global(cwd, "adder", "def adder(a, b):\n    return a + b\n",
                         model="qwen", note="first cut")
    save_global(cwd, "adder", "def adder(a, b):\n    return b + a\n",
                         model="fable", note="commutative, obviously")

    report = tbmod.history_of(cwd, "adder")

    record = tbmod.discover(cwd)["adder"]
    assert str(record.path) in report
    assert {"1", "2"} <= numbers(report, record.path)
    assert "qwen" in report and "first cut" in report
    assert "fable" in report and "commutative, obviously" in report
    # The report also says which archived bodies are there to restore.
    (record.path.parent / ".history" / "adder.r1.py").unlink()
    assert tbmod.history_of(cwd, "adder") != report


def test_discover_records_a_syntax_error_as_broken_and_still_indexes_the_rest(ctx):
    cwd = Path(ctx.cwd)
    directory = tbmod.layers(cwd)[0].directory
    directory.mkdir(parents=True)
    (directory / "good.py").write_text("def good():\n    return 1\n", encoding="utf-8")
    (directory / "bad.py").write_text("def bad(:\n    pass\n", encoding="utf-8")

    found = tbmod.discover(cwd)

    assert set(found) == {"good", "bad"}
    assert found["good"].error == ""
    assert "1" in found["bad"].error
    listing = tbmod.describe(cwd)
    assert "good" in listing and "bad" in listing and found["bad"].error in listing


def test_a_project_tool_shadows_a_global_tool_of_the_same_name(ctx):
    cwd = Path(ctx.cwd)
    global_dir, project_dir = tbmod.layers(cwd)[0].directory, project_toolbox(cwd)
    for directory, body in ((global_dir, "return 'global'"), (project_dir, "return 'project'")):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "who.py").write_text(f"def who():\n    {body}\n", encoding="utf-8")

    record = tbmod.discover(cwd)["who"]

    assert record.scope == tbmod.PROJECT
    assert "return 'project'" in record.path.read_text(encoding="utf-8")


def test_toolbox_rejects_a_body_that_does_not_parse_before_touching_disk(ctx):
    cwd = Path(ctx.cwd)
    tbmod.write_revision(cwd, "adder", "def adder():\n    return 1\n", model="qwen")

    report = tbmod.write_revision(cwd, "adder", "def adder(:\n    pass\n", model="fable")

    assert report.startswith("ERROR") and "adder" in report and "1" in report
    assert "return 1" in tbmod.discover(cwd)["adder"].path.read_text(encoding="utf-8")
    assert tbmod.discover(cwd)["adder"].revision == 1


def test_the_shipped_example_is_seeded_once_and_an_edited_copy_is_left_alone(ctx):
    cwd = Path(ctx.cwd)

    first = tbmod.toolbox(action="list", context=ctx)
    path = tbmod.layers(cwd)[0].directory / "word_frequencies.py"

    assert "word_frequencies" in first
    assert path.is_file()

    edited = "def word_frequencies(text, limit=1):\n    return [('mine', limit)]\n"
    path.write_text(edited, encoding="utf-8")
    tbmod.toolbox(action="list", context=ctx)

    assert path.read_text(encoding="utf-8") == edited

    path.unlink()
    assert "word_frequencies" not in tbmod.toolbox(action="list", context=ctx)
    assert not path.exists()


def test_history_and_restore_reach_a_global_tool_a_project_copy_hides(ctx):
    cwd = Path(ctx.cwd)
    project_toolbox(cwd)
    save_global(cwd, "bar", "def bar():\n    return 'g1'\n")
    save_global(cwd, "bar", "def bar():\n    return 'g2'\n")
    tbmod.write_revision(cwd, "bar", "def bar():\n    return 'p1'\n", scope="local")

    global_file, project_file = tbmod.layers(cwd)[0].directory / "bar.py", project_toolbox(cwd) / "bar.py"
    assert str(project_file) in tbmod.toolbox(action="history", name="bar", context=ctx)
    history = tbmod.toolbox(action="history", name="bar", scope="global", context=ctx)
    assert str(global_file) in history and "2" in numbers(history, global_file)

    restored = tbmod.toolbox(action="restore", name="bar", revision=1, scope="global", context=ctx)
    assert str(global_file) in restored and saved_header(global_file)["revision"] == 3
    assert "'g1'" in global_file.read_text()
    assert "'p1'" in project_file.read_text()


def test_toolbox_save_accepts_an_explicit_source(ctx):
    result = tbmod.toolbox(action="save", name="adder", note="by hand",
                           source="def adder(a, b):\n    return a + b\n", context=ctx)

    assert not result.startswith("ERROR")
    record = tbmod.discover(Path(ctx.cwd))["adder"]
    assert record.scope == tbmod.SHELF and record.revision == 1
    assert record.history[0]["note"] == "by hand"


def test_toolbox_save_refuses_source_without_the_named_definition(ctx):
    cwd = Path(ctx.cwd)
    original = "def adder(a, b):\n    return a + b\n"
    tbmod.write_revision(cwd, "adder", original)
    path = tbmod.discover(cwd)["adder"].path
    before = path.read_bytes()

    result = tbmod.toolbox(action="save", name="adder",
                           source="def other():\n    return 1\n", context=ctx)

    assert path.read_bytes() == before
    assert result.startswith("ERROR")
    assert tbmod.discover(cwd)["adder"].revision == 1
    assert archived_revisions(tbmod.discover(cwd)["adder"]) == []


def test_model_facing_cap_uses_the_js_limit_knob_and_names_it_in_the_marker(ctx):
    ctx.max_tool_result_bytes = 200

    capped = results.cap_for_model("x" * 5000, ctx).model

    assert len(capped.encode("utf-8")) <= 200
    assert "TOOL_RESULT_MAX" in capped and "200" in capped


def test_model_facing_cap_of_zero_cuts_nothing(ctx):
    ctx.max_tool_result_bytes = 0
    text = "x" * 300_000

    assert results.cap_for_model(text, ctx) == text


def test_save_refuses_an_explicit_source_that_reads_an_undefined_name(ctx):
    report = tbmod.toolbox(action="save", name="over", source=(
        "def over(n):\n"
        "    return n > THRESHOLD\n"
    ), context=ctx)

    directory = tbmod.save_layer(Path(ctx.cwd)).directory
    assert report.startswith("ERROR") and "THRESHOLD" in report
    assert not (directory / "over.py").exists()


def test_an_explicit_source_with_its_own_imports_saves_cleanly(ctx):
    report = tbmod.toolbox(action="save", name="mean", source=(
        "import statistics\n"
        "\n"
        "def mean(values):\n"
        "    return statistics.fmean(values)\n"
    ), context=ctx)

    assert not report.startswith("ERROR")
    assert "import statistics" in (tbmod.save_layer(Path(ctx.cwd)).directory / "mean.py").read_text()


def test_saving_to_global_archives_the_global_body_even_when_a_project_copy_shadows_it(ctx):
    """discover() lets project shadow global; save must not trust that view."""
    cwd = Path(ctx.cwd)
    global_dir, project_dir = tbmod.layers(cwd)[0].directory, project_toolbox(cwd)
    tbmod.write_revision(cwd, "summarise", "def summarise():\n    return 'g1'\n",
                         model="qwen", scope="global")
    tbmod.write_revision(cwd, "summarise", "def summarise():\n    return 'p1'\n",
                         model="fable", scope="local")

    report = tbmod.write_revision(cwd, "summarise", "def summarise():\n    return 'g2'\n",
                                  model="opus", scope="global")

    archived = global_dir / ".history" / "summarise.r1.py"
    assert str(global_dir / "summarise.py") in report and "2" in numbers(report, global_dir / "summarise.py")
    assert "qwen" in report and "opus" in report and "fable" not in report
    assert archived.is_file()
    assert "return 'g1'" in archived.read_text(encoding="utf-8")
    assert "return 'g2'" in (global_dir / "summarise.py").read_text(encoding="utf-8")
    assert "return 'p1'" in (project_dir / "summarise.py").read_text(encoding="utf-8")


def test_type_parameters_bind_their_names():
    assert tbmod.unbound_names("def first[T](items: list[T]) -> T:\n    return items[0]\n") == []


def test_nested_match_capture_does_not_satisfy_outer_reference(ctx):
    assert not tbmod.toolbox(action="save", name="entry", source="def entry(): return 1",
                             context=ctx).startswith("ERROR")
    source = """def entry():
    def nested(value):
        match value:
            case {"key": detail}:
                return detail
    return detail
"""
    refused = tbmod.toolbox(action="save", name="entry", source=source, context=ctx)

    assert refused.startswith("ERROR") and "detail" in refused
    record = tbmod.discover(Path(ctx.cwd))["entry"]
    assert record.revision == 1 and archived_revisions(record) == []


def test_conditional_global_assignment_does_not_satisfy_every_read():
    source = """def get_count(initialize):
    global counter
    if initialize:
        counter = 42
    return counter
"""
    assert tbmod.unbound_names(source) == ["counter"]



def test_nested_class_body_cannot_read_the_outer_class_namespace():
    source = """class Outer:
    value = 1
    class Inner:
        attr = value
"""
    assert tbmod.unbound_names(source) == ["value"]


# --- the toolbox on a live kernel ---------------------------------------------


@needs_kernel
def test_a_tool_saved_from_the_kernel_loads_into_a_fresh_one_with_its_imports(ctx):
    cwd = Path(ctx.cwd)
    kernel.kernel(code=(
        "import statistics\n"
        "def spread(values):\n"
        "    return statistics.fmean(values)\n"
    ), context=ctx)

    saved = tbmod.toolbox(action="save", name="spread", note="mean of a list", context=ctx)
    body = (tbmod.save_layer(cwd).directory / "spread.py").read_text(encoding="utf-8")

    kernel.kernel(restart=True, context=ctx)
    assert "NameError" in kernel.kernel(code="spread([1, 2, 3])", context=ctx)

    loaded = tbmod.toolbox(action="load", context=ctx)
    used = kernel.kernel(code="spread([2, 4, 6])", context=ctx)

    assert "import statistics" in saved
    assert "import statistics" in body
    assert "spread" in loaded and "test-model" in loaded
    assert "4.0" in used


@needs_kernel
def test_saved_function_carries_aliased_imported_classes_and_functions(ctx):
    kernel.kernel(code=(
        "from pathlib import Path as FilePath\n"
        "from dataclasses import replace as copy_with\n"
        "from os.path import basename\n"
        "def revised(record, path):\n"
        "    return copy_with(record, name=basename(FilePath(path)))\n"
    ), context=ctx)

    tbmod.toolbox(action="save", name="revised", context=ctx)
    directory = tbmod.save_layer(Path(ctx.cwd)).directory
    restored = {}
    body = (directory / "revised.py").read_text()
    assert "from pathlib import Path as FilePath" in body
    assert "from os.path import basename" in body
    exec(body, restored)

    from dataclasses import dataclass

    @dataclass
    class Record:
        name: str

    assert restored["revised"](Record("old"), "/tmp/new") == Record("new")


@needs_kernel
def test_dynamic_redefinition_never_saves_the_earlier_cell(ctx):
    kernel.kernel(code="def current(): return 1", context=ctx)
    tbmod.toolbox(action="save", name="current", context=ctx)
    kernel.kernel(code=(
        "from functools import cache, wraps\n"
        "exec('@cache\\n@wraps(current)\\ndef current(): return 2')"
    ), context=ctx)

    report = tbmod.toolbox(action="save", name="current", context=ctx)

    record = tbmod.discover(Path(ctx.cwd))["current"]
    assert report.startswith("ERROR") and "source" in report
    assert record.revision == 1
    assert archived_revisions(record) == []


@needs_kernel
def test_class_save_requires_the_source_of_the_live_class(ctx):
    kernel.kernel(code="class Thing: v = 1", context=ctx)
    tbmod.toolbox(action="save", name="Thing", context=ctx)
    record = tbmod.discover(Path(ctx.cwd))["Thing"]
    restored = {}
    exec(record.path.read_text(), restored)
    assert restored["Thing"].v == 1

    kernel.kernel(code="exec('class Thing: v = 2')", context=ctx)
    report = tbmod.toolbox(action="save", name="Thing", context=ctx)
    assert report.startswith("ERROR") and "source" in report
    assert tbmod.discover(Path(ctx.cwd))["Thing"].revision == 1


@needs_kernel
def test_load_reports_a_broken_tool_by_name_and_still_loads_the_healthy_ones(ctx):
    directory = tbmod.layers(Path(ctx.cwd))[0].directory
    directory.mkdir(parents=True)
    (directory / "healthy.py").write_text("def healthy():\n    return 'ok'\n", encoding="utf-8")
    (directory / "unparseable.py").write_text("def unparseable(:\n", encoding="utf-8")
    (directory / "exploding.py").write_text("raise RuntimeError('boom at import')\n",
                                            encoding="utf-8")

    report = tbmod.toolbox(action="load", context=ctx)

    assert "healthy" in report
    assert "unparseable" in report and tbmod.discover(Path(ctx.cwd))["unparseable"].error in report
    assert "exploding" in report and "boom at import" in report
    assert "'ok'" in kernel.kernel(code="healthy()", context=ctx)


@needs_kernel
def test_a_tool_whose_module_level_calls_a_sibling_loads_whatever_its_name(ctx):
    """Alphabetical order decides nothing: the sibling may sort after the caller."""
    directory = tbmod.layers(Path(ctx.cwd))[0].directory
    directory.mkdir(parents=True)
    (directory / "leaf.py").write_text("def leaf(n):\n    return n + 1\n", encoding="utf-8")
    (directory / "amodulelevel.py").write_text("VALUE = leaf(3)\n", encoding="utf-8")
    (directory / "zsolo.py").write_text("SOLO = never_defined(1)\n", encoding="utf-8")

    report = tbmod.toolbox(action="load", context=ctx)

    assert "amodulelevel" in report and "leaf" in report
    assert "zsolo" in report and "never_defined" in report
    assert "'leaf' is not defined" not in report
    assert "value 4" in kernel.kernel(code="print('value', VALUE)", context=ctx)


@needs_kernel
def test_save_accepts_a_definition_that_calls_an_already_saved_tool(ctx):
    """Load execs every tool file into one namespace, so a sibling resolves."""
    kernel.kernel(code="def leaf(n):\n    return n * 2\n", context=ctx)
    tbmod.toolbox(action="save", name="leaf", note="doubles", context=ctx)
    kernel.kernel(code="def composite(n):\n    return leaf(n) + 1\n", context=ctx)

    report = tbmod.toolbox(action="save", name="composite", note="uses leaf", context=ctx)

    assert not report.startswith("ERROR")
    assert "composite" in report
    kernel.kernel(restart=True, context=ctx)
    tbmod.toolbox(action="load", context=ctx)
    assert "9" in kernel.kernel(code="print(composite(4))", context=ctx)


@needs_kernel
def test_a_refused_save_leaves_the_previous_revision_and_history_alone(ctx):
    cwd = Path(ctx.cwd)
    kernel.kernel(code=(
        "def shout(text):\n"
        "    return text\n"
        "PREFIX = '>> '\n"
    ), context=ctx)
    assert not tbmod.toolbox(action="save", name="shout", note="plain", context=ctx).startswith("ERROR")
    kernel.kernel(code="def shout(text):\n    return PREFIX + text\n", context=ctx)

    report = tbmod.toolbox(action="save", name="shout", note="loud", context=ctx)

    record = tbmod.discover(cwd)["shout"]
    assert report.startswith("ERROR") and "PREFIX" in report
    assert record.revision == 1
    assert [entry["note"] for entry in record.history] == ["plain"]
    assert archived_revisions(record) == []


@needs_kernel
def test_toolbox_load_and_save_refuse_while_a_cell_runs_and_leave_it_running(ctx):
    kernel.kernel(code="def keep():\n    return 1\n", context=ctx)
    kernel.kernel(code="import os, time\nwhile not os.path.exists('go'): time.sleep(0.01)\nprint('cell done')",
                  timeout=1, context=ctx)

    load = tbmod.toolbox(action="load", context=ctx)
    save = tbmod.toolbox(action="save", name="keep", note="n", context=ctx)

    assert load.startswith("ERROR") and save.startswith("ERROR")
    (ctx.cwd / "go").touch()
    finished = kernel.kernel(action="wait", timeout=30, context=ctx)
    assert "cell done" in finished
    assert "KeyboardInterrupt" not in finished


@needs_kernel
def test_save_accepts_match_captures_and_calls_through_tools(ctx):
    kernel.kernel(code=(
        "def head(value):\n"
        "    match value:\n"
        "        case [first, *rest]:\n"
        "            return first, rest\n"
        "        case {'key': found, **others}:\n"
        "            return found, others\n"
        "    return tools.names()\n"
    ), context=ctx)

    report = tbmod.toolbox(action="save", name="head", note="n", context=ctx)

    assert not report.startswith("ERROR")


@needs_kernel
def test_wrapped_replacement_never_revises_a_tool_with_its_old_body(ctx):
    kernel.kernel(code="def current(): return 1", context=ctx)
    assert not tbmod.toolbox(action="save", name="current", context=ctx).startswith("ERROR")
    kernel.kernel(code=(
        "from functools import wraps\n"
        "@wraps(current)\n"
        "def replacement(): return 2\n"
        "current = replacement"
    ), context=ctx)
    assert "live 2" in kernel.kernel(code="print('live', current())", context=ctx)

    report = tbmod.toolbox(action="save", name="current", context=ctx)

    assert report.startswith("ERROR") and "source" in report
    record = tbmod.discover(Path(ctx.cwd))["current"]
    assert record.revision == 1 and archived_revisions(record) == []


@needs_kernel
def test_default_reads_import_even_when_the_parameter_has_the_same_name(ctx):
    kernel.kernel(code="from math import sqrt\ndef calc(sqrt=sqrt): return sqrt(81)", context=ctx)
    assert not tbmod.toolbox(action="save", name="calc", context=ctx).startswith("ERROR")
    kernel.kernel(restart=True, context=ctx)

    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    assert "result 9.0" in kernel.kernel(code="print('result', calc())", context=ctx)


@needs_kernel
def test_class_recording_survives_shadowed_import_and_toolbox_reload(ctx):
    result = kernel.kernel(code=(
        "__import__ = None\n"
        "class Thing: v = 42\n"
        "print('result', Thing.v)"
    ), context=ctx)
    assert "result 42" in result
    assert not tbmod.toolbox(action="save", name="Thing", context=ctx).startswith("ERROR")
    kernel.kernel(restart=True, context=ctx)

    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    assert not tbmod.toolbox(action="save", name="Thing", context=ctx).startswith("ERROR")
    assert tbmod.discover(Path(ctx.cwd))["Thing"].revision == 2
    kernel.kernel(restart=True, context=ctx)
    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    assert "result 42" in kernel.kernel(code="print('result', Thing.v)", context=ctx)


@needs_kernel
def test_saved_tool_can_bind_a_global_before_reading_it(ctx):
    kernel.kernel(code=(
        "def set_count(increment):\n"
        "    global counter\n"
        "    counter = 41\n"
        "    if increment:\n"
        "        counter += 1\n"
        "    return counter"
    ), context=ctx)
    assert not tbmod.toolbox(action="save", name="set_count", context=ctx).startswith("ERROR")
    kernel.kernel(restart=True, context=ctx)

    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    result = kernel.kernel(code="print('count', set_count(True), set_count(False))", context=ctx)
    assert "count 42 41" in result


@needs_kernel
def test_same_name_wrap_needing_the_previous_binding_keeps_the_loadable_revision(ctx):
    kernel.kernel(code="def current(): return 1", context=ctx)
    assert not tbmod.toolbox(action="save", name="current", context=ctx).startswith("ERROR")
    kernel.kernel(code=(
        "from functools import wraps\n"
        "@wraps(current)\n"
        "def current(): return 2"
    ), context=ctx)
    assert "live 2" in kernel.kernel(code="print('live', current())", context=ctx)

    refused = tbmod.toolbox(action="save", name="current", context=ctx)

    assert refused.startswith("ERROR") and "current" in refused
    record = tbmod.discover(Path(ctx.cwd))["current"]
    assert record.revision == 1 and archived_revisions(record) == []
    kernel.kernel(restart=True, context=ctx)
    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    assert "saved 1" in kernel.kernel(code="print('saved', current())", context=ctx)


@needs_kernel
@pytest.mark.parametrize("nested", [False, True])
def test_class_body_cannot_use_the_previous_binding_of_the_tool(ctx, nested):
    kernel.kernel(code="def same_name(): return 1", context=ctx)
    assert not tbmod.toolbox(action="save", name="same_name", context=ctx).startswith("ERROR")
    body = (
        "    @wraps(same_name)\n"
        "    def run(self): return 2"
    )
    if nested:
        body = "    class Inner:\n" + "\n".join("    " + line for line in body.splitlines())
    kernel.kernel(code="from functools import wraps\nclass same_name:\n" + body, context=ctx)
    call = "same_name.Inner().run()" if nested else "same_name().run()"
    assert "live 2" in kernel.kernel(code=f"print('live', {call})", context=ctx)

    refused = tbmod.toolbox(action="save", name="same_name", context=ctx)

    assert refused.startswith("ERROR") and "same_name" in refused
    record = tbmod.discover(Path(ctx.cwd))["same_name"]
    assert record.revision == 1 and archived_revisions(record) == []
    kernel.kernel(restart=True, context=ctx)
    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    assert "saved 1" in kernel.kernel(code="print('saved', same_name())", context=ctx)


@needs_kernel
def test_nested_class_method_can_refer_to_its_tool_after_load(ctx):
    source = """from math import sqrt

class Counter:
    class Inner:
        def run(self, number=sqrt(16)):
            global counter
            counter = number
            if counter:
                return 1 + Counter.Inner().run(counter - 1)
            return 0
"""
    kernel.kernel(code=source, context=ctx)
    assert not tbmod.toolbox(action="save", name="Counter", context=ctx).startswith("ERROR")
    kernel.kernel(restart=True, context=ctx)

    assert "BROKEN" not in tbmod.toolbox(action="load", context=ctx)
    result = kernel.kernel(code="print('count', Counter.Inner().run())", context=ctx)
    assert "count 4" in result
