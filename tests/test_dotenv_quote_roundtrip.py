"""Saved dotenv values roundtrip through the same reader used at startup."""

import pytest

from js import dotenv, install


@pytest.mark.parametrize("value", [
    "both' #and\" space", "one' two\" three", "#", " leading and trailing ",
    "back\\slash and \"quote\"", "literal\\n not newline", "actual\nnewline",
    "tabs\tand\rcarriage", "Unicode: 界 🐒", "line\u2028separator", "", "ends\\", "space ends\\",
])
def test_save_key_value_roundtrips(tmp_path, value):
    path = tmp_path / ".env"
    path.write_text("UNRELATED=keep\nKEY=old\n", encoding="utf-8")
    install.save_key(path, "KEY", value)
    assert dotenv.parse(path.read_text(encoding="utf-8")) == {"UNRELATED": "keep", "KEY": value}


@pytest.mark.parametrize("source, expected", [
    (r'KEY="C:\path\docs"', r"C:\path\docs"),
    (r"KEY='literal\n\t\path'", r"literal\n\t\path"),
    (r'KEY="a\\b\"c" # tail', 'a\\b"c'),
])
def test_quote_escape_contract(source, expected):
    assert dotenv.parse(source) == {"KEY": expected}


@pytest.mark.parametrize("source, expected", [
    ('KEY="x" trailing', '"x" trailing'), ('KEY="x"y', '"x"y'),
    ('KEY="unterminated', '"unterminated'), ("KEY='unterminated", "'unterminated"),
    ("KEY='it''s'", "it''s"),
])
def test_quotes_that_do_not_close_the_value_read_as_text(source, expected):
    assert dotenv.parse("BEFORE=one\n" + source + "\nAFTER=two\n") == {
        "BEFORE": "one", "KEY": expected, "AFTER": "two"}


@pytest.mark.parametrize("source, expected", [
    (r'KEY="C:\users\bob"', "C:\\users\bob"),  # \u without four hex digits is literal; \b is an escape
    (r'KEY="bad\uZZZZ"', r"bad\uZZZZ"),
    ('KEY="tab\there"', "tab\there"),  # a real TAB inside the quotes
    (r'KEY="caf\u00e9 \ud83d\ude00"', "caf\u00e9 \U0001f600"),
])
def test_double_quoted_values_decode_json_escapes_leniently(source, expected):
    assert dotenv.parse(source) == {"KEY": expected}


@pytest.mark.parametrize("source", [r'KEY="\u0000"', 'KEY="nul\x00inside"', r'KEY="\ud800"', r'KEY="\udc00x"'])
def test_a_value_no_environment_can_hold_is_skipped(tmp_path, source):
    assert dotenv.parse("BEFORE=one\n" + source + "\nAFTER=two\n") == {"BEFORE": "one", "AFTER": "two"}
    (tmp_path / ".env").write_text(source + "\n", encoding="utf-8")
    env = {}
    dotenv.load(tmp_path, environ=env, settings={"DOTENV_WALK_UP": False})
    assert "KEY" not in env
