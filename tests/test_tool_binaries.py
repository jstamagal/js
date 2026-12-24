from __future__ import annotations

from pathlib import Path

from js import tool_binaries
from js.toolkit.core import ToolContext


def test_saved_download_leaves_only_its_file_in_the_directory(tmp_path, monkeypatch):
    from types import SimpleNamespace

    directory = tmp_path / "project"
    directory.mkdir()

    def start(argv, **kwargs):
        partial = Path(next(arg[6:] for arg in argv if arg.startswith("--dir=")))
        (partial / next(arg[6:] for arg in argv if arg.startswith("--out="))).write_bytes(b"payload")
        return SimpleNamespace(returncode=0, poll=lambda: 0, terminate=None)

    monkeypatch.setattr(tool_binaries.subprocess, "Popen", start)
    tool_binaries.download_with_aria2("aria2c", "https://example.test/file", directory / "file",
                                      timeout_s=5)

    assert sorted(path.name for path in directory.iterdir()) == ["file"]


def test_resolve_binary_prefers_js_tools_before_path(tmp_path: Path, monkeypatch) -> None:
    managed = tmp_path / "rg"
    managed.write_text("managed ripgrep")
    managed.chmod(0o755)
    monkeypatch.setattr(tool_binaries, "TOOLS_DIR", tmp_path)
    monkeypatch.setattr(tool_binaries.shutil, "which", lambda _name: "/usr/bin/rg")

    assert tool_binaries.resolve_binary("rg") == str(managed)


def test_resolve_binary_falls_back_to_path_before_install(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tool_binaries, "TOOLS_DIR", tmp_path)
    monkeypatch.setattr(tool_binaries.shutil, "which", lambda name: f"/path/bin/{name}")

    assert tool_binaries.resolve_binary("rg") == "/path/bin/rg"


def test_shell_puts_the_managed_binary_directory_first_on_path(tmp_path, monkeypatch):
    """fd, bat and fzf are downloaded for a command to call by name."""
    from js.toolkit import shell

    monkeypatch.setattr(shell, "TOOLS_DIR", tmp_path / "bin")
    context = ToolContext(cwd=tmp_path)

    result = shell.shell(command="printf %s \"$PATH\"", context=context)

    assert result.startswith(str(tmp_path / "bin") + ":")


def test_registered_download_policy_reaches_aria2_arguments(tmp_path):
    from js import settings

    settings.bind_live_settings({"DOWNLOAD_SPLITS_MAX": 2, "DOWNLOAD_RETRIES_MAX": 1})
    argv = tool_binaries.aria2_argv("aria2c", "https://example.test/file", tmp_path / "partial", timeout_s=30)
    assert "--split=2" in argv
    assert "--max-tries=1" in argv
