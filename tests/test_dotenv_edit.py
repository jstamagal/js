"""`dotenv.set_value`: one name's line changes in place or goes,
every other line stays, and the file is left mode 600."""

from __future__ import annotations

import stat
from pathlib import Path

from js import dotenv

BEFORE = "# keys for js\nTAVILY_API_KEY=old\n\nexport EXA_API_KEY='exa' # inline\nOTHER=1\n"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_set_value_rewrites_the_line_where_it_stands(tmp_path):
    env = tmp_path / ".env"
    env.write_text(BEFORE)
    env.chmod(0o644)

    assert dotenv.set_value(env, "TAVILY_API_KEY", "new") is True

    assert env.read_text() == BEFORE.replace("TAVILY_API_KEY=old", "TAVILY_API_KEY=new")
    assert _mode(env) == 0o600


def test_set_value_keeps_export_and_drops_a_later_duplicate(tmp_path):
    env = tmp_path / ".env"
    env.write_text(BEFORE + "EXA_API_KEY=stale\n")

    dotenv.set_value(env, "EXA_API_KEY", "fresh")

    lines = env.read_text().splitlines()
    assert lines == ["# keys for js", "TAVILY_API_KEY=old", "", "export EXA_API_KEY=fresh", "OTHER=1"]
    assert dotenv.parse(env.read_text())["EXA_API_KEY"] == "fresh"


def test_set_value_appends_a_new_name_and_quotes_what_needs_it(tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1")   # no newline at the end

    dotenv.set_value(env, "B", "two words # and 'quotes'")

    assert env.read_text().startswith("A=1\nB=")
    assert dotenv.parse(env.read_text()) == {"A": "1", "B": "two words # and 'quotes'"}


def test_set_value_makes_the_file_mode_600(tmp_path):
    env = tmp_path / "auth" / ".env"

    assert dotenv.set_value(env, "TYPESAFE_API_KEY", "k") is True

    assert env.read_text() == "TYPESAFE_API_KEY=k\n"
    assert _mode(env) == 0o600


def test_set_value_writes_through_a_symlink(tmp_path):
    real = tmp_path / "real.env"
    real.write_text("A=1\n")
    link = tmp_path / ".env"
    link.symlink_to(real)

    dotenv.set_value(link, "A", "2")

    assert link.is_symlink()
    assert real.read_text() == "A=2\n"


def test_unset_takes_every_line_of_the_name_out(tmp_path):
    env = tmp_path / ".env"
    env.write_text(BEFORE + "TAVILY_API_KEY=again\n")
    env.chmod(0o644)

    assert dotenv.set_value(env, "TAVILY_API_KEY", None) is True

    assert env.read_text() == "# keys for js\n\nexport EXA_API_KEY='exa' # inline\nOTHER=1\n"
    assert _mode(env) == 0o600


def test_unset_of_a_name_not_there_changes_nothing(tmp_path):
    env = tmp_path / ".env"
    env.write_text(BEFORE)

    assert dotenv.set_value(env, "NOPE", None) is False
    assert env.read_text() == BEFORE
    assert dotenv.set_value(tmp_path / "missing.env", "NOPE", None) is False
    assert not (tmp_path / "missing.env").exists()
