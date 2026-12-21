"""`model_roles.set_role`: a role's model goes into MODEL_ROLES of the
settings file (default's into MODEL), and clearing it takes the role back to
its fallback."""

from __future__ import annotations

from js import model_roles, settings, settings_file


def _file(path) -> dict:
    return settings_file.read(path).settings


def _roles(path) -> dict:
    return settings.get_dotted(_file(path), settings.spec_for("MODEL_ROLES").path, None)


def test_a_role_with_an_effort_is_written_as_an_object(tmp_path):
    path = tmp_path / "settings.json"

    model_roles.set_role(path, "vision", "cpa/gemini-3", "high")
    model_roles.set_role(path, "fast", "cpa/flash")

    roles = _roles(path)
    assert roles["vision"] == {"model": "cpa/gemini-3", "effort": "high"}
    assert roles["fast"] == "cpa/flash"
    assert model_roles.resolve("vision", _file(path)) == model_roles.Assignment("cpa/gemini-3", "high", "vision")


def test_a_file_without_roles_keeps_the_stock_ones(tmp_path):
    path = tmp_path / "settings.json"
    stock = settings.spec_for("MODEL_ROLES").default

    model_roles.set_role(path, "vision", "cpa/gemini-3")

    assert _roles(path) == {**stock, "vision": "cpa/gemini-3"}


def test_clearing_a_role_takes_it_back_to_its_fallback(tmp_path):
    path = tmp_path / "settings.json"
    model_roles.set_role(path, "vision", "cpa/gemini-3")
    model_roles.set_role(path, "smol", None)
    model_roles.set_role(path, "visual-design", "cpa/design")

    model_roles.set_role(path, "visual-design", None)

    layer = {**_file(path), "MODEL": "cpa/main"}
    assert "visual-design" not in _roles(path)
    assert "smol" not in _roles(path)
    assert model_roles.own("visual-design", layer) is None
    assert model_roles.resolve("visual-design", layer).source == "vision"
    assert model_roles.resolve("smol", layer) == model_roles.Assignment("cpa/main", None, "default")


def test_the_default_role_is_model(tmp_path):
    path = tmp_path / "settings.json"

    model_roles.set_role(path, "default", "cpa/main", "high")
    assert settings.knob(_file(path), "MODEL") == "cpa/main"
    assert settings.knob(_file(path), "EFFORT") == "high"
    assert _roles(path) is None

    model_roles.set_role(path, "default", None)
    assert "MODEL" not in _file(path)
