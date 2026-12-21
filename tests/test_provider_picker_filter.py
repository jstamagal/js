"""The provider typeahead ignores spaces and case and matches from a word boundary."""

import pytest

from js import login_cli, login_tui, login_tui_kit, login_tui_providers, logins
from js.login_tui_kit import PickItem


class App:
    """What a picker needs of the screen: a stack it closes itself off."""

    hidden = False

    def __init__(self):
        self.stack = []

    def push(self, view):
        self.stack.append(view)

    def pop(self):
        self.stack.pop()


@pytest.fixture(autouse=True)
def own_store(monkeypatch, tmp_path):
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "logins")


def _pick(query, names):
    """The row Enter picks after ``query`` is typed into the provider
    picker's filter, or None when nothing matches."""
    picked = []
    app = App()
    picker = login_tui_kit.ListPicker(app, "Provider", [PickItem(name, [("value", name)], name) for name in names],
                                      picked.append, match=login_tui_kit.typeahead_matches)
    app.push(picker)
    for char in query:
        picker.key(char)
    picker.key("enter")
    return picked[0] if picked else None


@pytest.mark.parametrize("query,expected", [
    ("open r", "OpenRouter"), (" Open   Router ", "OpenRouter"), ("OPENROUTER", "OpenRouter"),
    ("router", None), ("open ai", None), ("   ", "OpenRouter"), ("", "OpenRouter"),
])
def test_single_word_name_accepts_a_spaced_prefix(query, expected):
    assert _pick(query, ["OpenRouter"]) == expected


@pytest.mark.parametrize("query,expected", [
    ("google vertex", "Google Vertex AI"), (" google   v ", "Google Vertex AI"), ("VERTEX AI", "Google Vertex AI"),
    ("google ai", None), ("oogle", None),
])
def test_multiword_name_matches_only_from_a_word_boundary_on(query, expected):
    assert _pick(query, ["Google Vertex AI"]) == expected


@pytest.mark.parametrize("query,provider", [("open ai a", "openai"), ("  ollama   loc  ", "ollama"),
                                            ("LLAMA.CPP", "llama.cpp")])
def test_real_provider_selection_picks_the_typed_provider(monkeypatch, query, provider):
    screen = login_tui.LoginScreen()
    login_tui_providers.open_add_picker(screen)
    for char in query:
        screen.key(char)
    screen.key("enter")
    form = screen.top()
    assert isinstance(form, login_tui_providers.ProviderForm)
    assert form.draft.provider_id == provider


@pytest.mark.parametrize("query", ["", " ", "\t  \n"])
def test_blank_filter_keeps_every_provider_row(query):
    rows = login_cli.provider_choices()
    assert rows
    assert all(login_tui_kit.typeahead_matches(f"{row.id} {row.name}", query) for row in rows)
