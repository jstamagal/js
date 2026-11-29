"""The provider typeahead ignores spaces and case and matches from a word boundary."""

import pytest

from js import curses_menu, login_cli, logins


class Screen:
    def __init__(self, query):
        self.keys = [*map(ord, query), 10, 27]

    def keypad(self, flag):
        pass

    def clear(self):
        pass

    def getmaxyx(self):
        return 24, 100

    def addstr(self, *args):
        pass

    def refresh(self):
        pass

    def getch(self):
        return self.keys.pop(0)


@pytest.fixture(autouse=True)
def headless_picker(monkeypatch, tmp_path):
    monkeypatch.setattr(curses_menu, "_use_terminal_colors", lambda: None)
    monkeypatch.setattr(curses_menu.curses, "curs_set", lambda value: None)
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")


def _pick(query, rows):
    return curses_menu._curses_picker(Screen(query), rows, "Provider", typeahead=True)


@pytest.mark.parametrize("query,expected", [
    ("open r", [0]), (" Open   Router ", [0]), ("OPENROUTER", [0]),
    ("router", None), ("open ai", None), ("   ", [0]), ("", [0]),
])
def test_single_word_name_accepts_a_spaced_prefix(query, expected):
    assert _pick(query, [("OpenRouter", "registry")]) == expected


@pytest.mark.parametrize("query,expected", [
    ("google vertex", [0]), (" google   v ", [0]), ("VERTEX AI", [0]),
    ("google ai", None), ("oogle", None),
])
def test_multiword_name_matches_only_from_a_word_boundary_on(query, expected):
    assert _pick(query, [("Google Vertex AI", "registry")]) == expected


@pytest.mark.parametrize("query,provider", [("open ai a", "openai"), ("  ollama   loc  ", "ollama"),
                                            ("LLAMA.CPP", "llama.cpp")])
def test_real_provider_selection_picks_the_typed_provider(monkeypatch, query, provider):
    monkeypatch.setattr(login_cli, "_menu", lambda fn, *args, **kwargs: fn(Screen(query), *args, **kwargs))
    assert login_cli._select_provider() == provider


@pytest.mark.parametrize("query", ["", " ", "\t  \n"])
def test_blank_filter_keeps_every_provider_row(query):
    rows = login_cli._login_provider_rows()
    assert rows
    assert all(curses_menu._typeahead_matches(" ".join(row), query) for row in rows)
