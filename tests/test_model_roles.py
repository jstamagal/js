"""`model_roles.set_role`: a role's main model, fallbacks and effort go into
MODEL_ROLES of the settings file, and clearing one takes it out."""

from __future__ import annotations

from js import model_roles, settings_file
from js.model_roles import Entry


def _file(path) -> dict:
    return settings_file.read(path).settings


def _roles(path) -> dict:
    return _file(path).get("MODEL_ROLES")


def test_a_role_is_written_in_its_shortest_form(tmp_path):
    path = tmp_path / "settings.json"

    model_roles.set_role(path, "vision", Entry("cpa/gemini-3", ("cpa/eyes", "gpt-luna >= 6"), "high"))
    model_roles.set_role(path, "fast", Entry("cpa/flash"))

    assert _roles(path) == {"vision": {"model": "cpa/gemini-3", "fallback": ["cpa/eyes", "gpt-luna >= 6"], "effort": "high"},
                            "fast": "cpa/flash"}
    assert model_roles.own("vision", _file(path)) == Entry("cpa/gemini-3", ("cpa/eyes", "gpt-luna >= 6"), "high")


def test_clearing_a_role_takes_it_back_to_what_it_borrows(tmp_path):
    path = tmp_path / "settings.json"
    model_roles.set_role(path, "vision", Entry("cpa/gemini-3"))
    model_roles.set_role(path, "visual-design", Entry("cpa/design"))

    model_roles.set_role(path, "visual-design", None)

    layer = _file(path)
    assert "visual-design" not in _roles(path) and model_roles.own("visual-design", layer) is None
    assert model_roles.lookup("visual-design", model_roles.table(layer)) == Entry("cpa/gemini-3")


def test_setting_the_default_role_takes_a_plain_model_out(tmp_path):
    path = tmp_path / "settings.json"
    settings_file.update(path, {"MODEL": "cpa/main"})
    # A plain MODEL is what the default role is until it is set.
    assert model_roles.own("default", _file(path)) == Entry("cpa/main")

    model_roles.set_role(path, "default", Entry("cpa/other", effort="high"))

    assert "MODEL" not in _file(path)
    assert _roles(path) == {"default": {"model": "cpa/other", "effort": "high"}}
