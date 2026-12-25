"""scripts/rust-build.sh: which Rust parts of js an install, a release and a
worktree get. Each holds a word of the source it was built from."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
CARGO = f"""#!/bin/sh
[ "$1" = clean ] || echo >> "$HOME/compiled"
exec {shutil.which("cargo")} "$@"
"""
PROGRAMS = ("js-term", "js-sessions")
LIBRARY = "js-files"


def git(where, *args):
    subprocess.run(["git", "-C", str(where), "-c", "user.name=js", "-c", "user.email=js@example.com", *args],
                   check=True, capture_output=True)


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    programs = tmp_path / "programs"
    programs.mkdir()
    for name, text in (("cargo", CARGO), ("zig", "#!/bin/sh\necho 0.15.2\n")):
        (programs / name).write_text(text)
        (programs / name).chmod(0o755)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("PATH", f"{programs}:{os.environ['PATH']}")
    main = tmp_path / "main"
    for name in PROGRAMS:
        (main / "rust" / name / "src").mkdir(parents=True)
        (main / "rust" / name / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nedition = "2024"\n')
    (main / "rust" / "Cargo.toml").write_text(f"[workspace]\nresolver = '3'\nmembers = {[*PROGRAMS, LIBRARY]}\n")
    (main / "rust" / LIBRARY / "src").mkdir(parents=True)
    (main / "rust" / LIBRARY / "Cargo.toml").write_text(
        f'[package]\nname = "{LIBRARY}"\nedition = "2024"\n[lib]\ncrate-type = ["cdylib"]\n')
    write(main, "one")
    subprocess.run(["cargo", "generate-lockfile", "--offline", "--quiet", "--manifest-path", main / "rust" / "Cargo.toml"],
                   check=True)
    (tmp_path / "compiled").unlink()
    (main / "scripts").mkdir()
    for name in ("rust-build.sh", "ghostty-zig.sh"):
        shutil.copy(SCRIPTS / name, main / "scripts")
    (main / "js").mkdir()
    (main / "js" / "py").touch()
    (main / ".gitignore").write_text("target/\ntools/\njs/rust-build\n")
    git(main, "init", "-q")
    commit(main, "one")
    return main


def write(where, word):
    for name in PROGRAMS:
        (where / "rust" / name / "src" / "main.rs").write_text(f'fn main() {{ print!("{word}") }}')
    (where / "rust" / LIBRARY / "src" / "lib.rs").write_text(
        f'#[unsafe(no_mangle)] pub static WORD: [u8; {len(word) + 6}] = *b"word:{word};";')


def commit(where, source):
    write(where, source)
    git(where, "add", ".")
    git(where, "commit", "-qm", source)


def start(where, *args):
    return subprocess.Popen([where / "scripts" / "rust-build.sh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def build(where, *args):
    """What it says when it worked, else None."""
    with start(where, *args) as running:
        said, _ = running.communicate()
    return said.decode() or "nothing" if running.returncode == 0 else None


def parts(where):
    """The word in each part that the js in ``where`` goes by."""
    source = (where / "js" / "rust-build").read_text().strip()
    built = where / "tools" / "bin"
    library = re.search(rb"word:(\w+);", (built / f"{LIBRARY}-{source}").read_bytes())
    return {subprocess.check_output([built / f"{name}-{source}"], text=True) for name in PROGRAMS} | {library[1].decode()}


def release(main, where):
    """What `just release` does: a commit's files, without .git, and the checkout's tools."""
    where.mkdir()
    subprocess.run(f"git -C {main} archive HEAD | tar -x -C {where}", shell=True, check=True)
    (where / "tools").mkdir()
    (where / "tools" / "bin").symlink_to(main / "tools" / "bin")
    return build(where, main)


def compiled(tmp_path):
    return (tmp_path / "compiled").read_text().count("\n")


def test_every_checkout_gets_the_parts_of_its_own_source_compiled_once(checkout, tmp_path):
    tree = tmp_path / "tree"
    git(checkout, "worktree", "add", "-q", str(tree))
    both = [start(checkout), start(tree)]
    assert [running.wait() for running in both] == [0, 0]
    assert parts(checkout) == parts(tree) == {"one"}
    assert compiled(tmp_path) == 1

    commit(checkout, "two")
    assert "Compiling" in build(checkout) and parts(checkout) == {"two"}
    assert release(checkout, tmp_path / "release") and parts(tmp_path / "release") == {"two"}
    assert build(tree) and parts(tree) == {"one"}
    (checkout / "rust" / "README.md").write_text("no crate is built from this")
    git(checkout, "add", ".")
    git(checkout, "commit", "-qm", "readme")
    assert release(checkout, tmp_path / "next") and parts(tmp_path / "next") == {"two"}
    assert compiled(tmp_path) == 2
    assert parts(tmp_path / "release") == {"two"}
    shutil.rmtree(checkout / "tools")
    shutil.rmtree(tmp_path / "cache")  # as at the first run: cargo is asked, and has nothing to compile
    assert build(checkout) == "nothing" and parts(checkout) == {"two"}


def test_uncommitted_and_broken_rust_reaches_no_other_source(checkout, tmp_path):
    tree = tmp_path / "tree"
    git(checkout, "worktree", "add", "-q", str(tree))
    write(checkout, "edited")
    assert build(checkout) and parts(checkout) == {"edited"}
    # Older files than the build they start from, which cargo alone takes for current.
    assert build(tree) and parts(tree) == {"one"}
    commit(checkout, "two")
    write(checkout, "edited")
    assert build(checkout)
    assert release(checkout, tmp_path / "release") and parts(tmp_path / "release") == {"two"}
    write(checkout, "again")
    assert build(checkout) and parts(checkout) == {"again"}

    commit(checkout, 'broken" "')
    assert not build(checkout)
    assert not release(checkout, tmp_path / "broken")
    git(checkout, "checkout", "-q", "HEAD~")
    assert build(checkout) and parts(checkout) == {"two"}
