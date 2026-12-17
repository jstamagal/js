"""The prompt derivation consumes the stock agent and the selected profile's add-ins."""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/derive-forge.py"


def _derive(tmp_path, profile, *source):
    ship, personal = tmp_path / "ship.md", tmp_path / "personal.md"
    ship.write_text("---\nname: forge\n---\nold\n")
    result = subprocess.run([sys.executable, str(SCRIPT), "--ship", str(ship), "--personal", str(personal), *source],
                            env={**os.environ, "JS_HOME": str(profile)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return ship.read_text(), personal.read_text()


def test_derive_forge_makes_the_stock_prompt_plain_for_forge(tmp_path):
    for text in _derive(tmp_path, tmp_path / "profile"):
        assert text.startswith("---\nname: forge\n---\n")
        assert "!{" not in text and "%%" not in text


def test_derive_forge_fills_add_in_slots_from_the_selected_profile_only_when_personal(tmp_path):
    profile = tmp_path / "profile"
    custom = profile / "etc/custom/voice.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("selected profile voice\n")
    source = tmp_path / "prompt.md"
    stock = (REPO / "defaults/agents/defaultagent/01-prompt.md").read_text()
    source.write_text(stock + "!{file %%JS_HOME%%/etc/custom/voice.md}\n")

    ship, personal = _derive(tmp_path, profile, "--source", str(source))

    assert "selected profile voice" in personal
    assert "selected profile voice" not in ship
    assert "!{" not in ship + personal
