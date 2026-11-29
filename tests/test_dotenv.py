from __future__ import annotations

from pathlib import Path

import pytest

from js import dotenv, paths, setting_layers


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the parent walk at tmp_path and unplug the global config `.env`.

    `candidate_files` climbs to the filesystem root, so a real `.env` in /tmp or
    the operator's home would otherwise bleed into these assertions.
    """
    monkeypatch.setattr(paths, "global_env_file", lambda: tmp_path / "no-such-config" / ".env")
    real = dotenv.candidate_files

    def bounded(cwd: Path | None = None, *, settings=None) -> list[Path]:
        return [path for path in real(cwd, settings=settings) if tmp_path in path.parents]

    monkeypatch.setattr(dotenv, "candidate_files", bounded)


def test_parse_handles_comments_quotes_and_export() -> None:
    parsed = dotenv.parse(
        "\n".join(
            [
                "# a comment",
                "",
                "TAVILY_API_KEY=plain",
                "export EXA_API_KEY=exported",
                "SERPER_API_KEY='single'",
                'CONTEXT7_API_KEY="double"',
                "TRAILING=value # trailing comment",
                "SPACED = spaced ",
                "EMPTY=",
                "not an assignment",
                "=novalue",
            ]
        )
    )
    assert parsed == {
        "TAVILY_API_KEY": "plain",
        "EXA_API_KEY": "exported",
        "SERPER_API_KEY": "single",
        "CONTEXT7_API_KEY": "double",
        "TRAILING": "value",
        "SPACED": "spaced",
        "EMPTY": "",
    }


@pytest.mark.parametrize("raw, expected", [
    ("KEY= # fill me", ""),
    ("KEY=\t# fill me", ""),
    ("KEY=value\t# comment", "value"),
    ("KEY=#literal", "#literal"),
    ("KEY=value#fragment", "value#fragment"),
    ('KEY= "#quoted" # comment', "#quoted"),
    ("KEY= '#quoted' # comment", "#quoted"),
])
def test_empty_and_whitespace_separated_comments(raw, expected):
    assert dotenv.parse(raw) == {"KEY": expected}


@pytest.mark.parametrize("prefix", ["export ", "export\t", "export \t "])
def test_export_keyword_accepts_horizontal_whitespace(prefix):
    assert dotenv.parse(f"{prefix}KEY=value # comment") == {"KEY": "value"}
    assert dotenv.parse("exporter=value\nexport=value") == {"exporter": "value", "export": "value"}


def test_load_fills_unset_names_and_never_overrides_real_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    (tmp_path / ".env").write_text("TAVILY_API_KEY=from-file\nEXA_API_KEY=from-file\n")
    env = {"TAVILY_API_KEY": "from-shell"}
    applied = dotenv.load(cwd=tmp_path, environ=env)
    assert env == {"TAVILY_API_KEY": "from-shell", "EXA_API_KEY": "from-file"}
    assert tmp_path / ".env" in applied


@pytest.mark.parametrize("quote", ["'", '"'])
def test_load_quoted_key_with_a_trailing_comment(tmp_path, monkeypatch, quote):
    _isolate(tmp_path, monkeypatch)
    (tmp_path / ".env").write_text(
        f"EXA_API_KEY={quote}fixture#key{quote} # account\n", encoding="utf-8"
    )
    env = {}

    dotenv.load(cwd=tmp_path, environ=env)

    assert env == {"EXA_API_KEY": "fixture#key"}


def test_load_walks_up_and_nearest_file_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    nested = tmp_path / "project" / "sub"
    nested.mkdir(parents=True)
    (tmp_path / ".env").write_text("TAVILY_API_KEY=outer\nSERPER_API_KEY=outer-only\n")
    (tmp_path / "project" / ".env").write_text("TAVILY_API_KEY=inner\n")
    env: dict[str, str] = {}
    dotenv.load(cwd=nested, environ=env)
    assert env == {"TAVILY_API_KEY": "inner", "SERPER_API_KEY": "outer-only"}


def test_load_is_a_no_op_without_any_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    env: dict[str, str] = {}
    assert dotenv.load(cwd=tmp_path, environ=env) == []
    assert env == {}


def test_global_config_env_is_the_lowest_precedence_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / ".env").write_text("TAVILY_API_KEY=global\nEXA_API_KEY=global-only\n")
    monkeypatch.setattr(paths, "global_env_file", lambda: config_dir / ".env")
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("TAVILY_API_KEY=project\n")
    env: dict[str, str] = {}
    dotenv.load(cwd=project, environ=env)
    assert env == {"TAVILY_API_KEY": "project", "EXA_API_KEY": "global-only"}


def test_search_tool_reads_a_key_supplied_only_by_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end the feature exists for: a .env-only key reaches the setting
    tavily_search reads."""

    _isolate(tmp_path, monkeypatch)
    (tmp_path / ".env").write_text("TAVILY_API_KEY=from-dotenv\n")
    # delenv records the pre-state, so the value load() writes into the real
    # os.environ is removed again at teardown.
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    dotenv.load(cwd=tmp_path)
    assert setting_layers.apply_env_overrides({})["TAVILY_API_KEY"] == "from-dotenv"


def test_registered_setting_can_stop_dotenv_parent_walk(tmp_path):
    child = tmp_path / "project"
    child.mkdir()
    (tmp_path / ".env").write_text("PARENT_VALUE=from-parent\n")
    env = {}
    dotenv.load(child, environ=env, settings={"DOTENV_WALK_UP": False})
    assert "PARENT_VALUE" not in env
