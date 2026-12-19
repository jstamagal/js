"""Q116: browse's screenshot success was `shot_path.exists()`, so a file
already at the path made obscura's silent no-write look like a fresh
screenshot."""
from __future__ import annotations

from js.toolkit import ToolContext, web_search
from js.toolkit.web_search import browse


def test_a_stale_file_at_the_screenshot_path_is_not_reported_as_the_new_screenshot(
    tmp_path, monkeypatch
):
    fake = tmp_path / "obscura"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr(web_search, "resolve_binary", lambda _name: str(fake))
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"stale")
    context = ToolContext(cwd=tmp_path)
    out = browse("https://example.com", screenshot="shot.png", context=context)
    assert out.startswith("ERROR:"), out
    assert "wrote no screenshot" in out
