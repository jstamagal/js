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
# The release that rust-build.sh downloads from is the folder $HOME/release; no test reaches the network.
CURL = """#!/bin/sh
echo >> "$HOME/asked"
while [ $# -gt 1 ]; do [ "$1" != -o ] || out="$2"; shift; done
cp "$HOME/release/${1##*/}" "$out" 2>/dev/null || exit 22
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
    for name, text in (("cargo", CARGO), ("curl", CURL), ("zig", "#!/bin/sh\necho 0.15.2\n")):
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


def publish(main, tmp_path, spoil=lambda folder: None):
    """The parts that ``main`` has, as the workflow packs them, and nothing kept here any more."""
    source = (main / "js" / "rust-build").read_text().strip()
    folder = tmp_path / f"{source}-{os.uname().machine}"
    folder.mkdir()
    for name in (*PROGRAMS, LIBRARY):
        shutil.copy(main / "tools" / "bin" / f"{name}-{source}", folder / name)
    spoil(folder)
    subprocess.run(f"sha256sum {' '.join(PROGRAMS)} {LIBRARY} > SHA256SUMS", shell=True, check=True, cwd=folder)
    os.utime(folder, (0, 0))  # built long before the others that are kept
    (tmp_path / "release").mkdir()
    packed = tmp_path / "release" / f"{folder.name}.tar.gz"
    subprocess.run(["tar", "-czf", packed, "-C", tmp_path, folder.name], check=True)
    shutil.rmtree(main / "tools")
    shutil.rmtree(tmp_path / "cache")
    (tmp_path / "compiled").unlink()
    (tmp_path / "asked").unlink()
    return packed


def test_the_release_s_parts_of_this_source_are_not_compiled_and_asked_for_once(checkout, tmp_path):
    assert build(checkout)
    publish(checkout, tmp_path)
    for old in range(5):
        (tmp_path / "cache" / "js" / "rust" / str(old)).mkdir(parents=True)
    assert build(checkout, "--kept") == "nothing"
    assert build(checkout) == "nothing" and parts(checkout) == {"one"}
    shutil.rmtree(checkout / "tools")
    assert build(checkout, "--kept") and build(checkout) and parts(checkout) == {"one"}
    assert (tmp_path / "asked").read_text().count("\n") == 1
    assert not (tmp_path / "compiled").exists()

    commit(checkout, "two")
    assert not build(checkout, "--kept")
    assert build(checkout) and parts(checkout) == {"two"} and compiled(tmp_path) == 1


def _half(packed):
    packed.write_bytes(packed.read_bytes()[:packed.stat().st_size // 2])


def _not_for_this_machine(folder):
    (folder / "js-term").write_bytes(b"\x7fELF of another machine")


@pytest.mark.parametrize("spoil,spoil_packed", [
    (lambda folder: None, _half),
    (lambda folder: None, lambda packed: packed.write_text("<html>not found</html>")),
    (_not_for_this_machine, lambda packed: None),
], ids=["half", "a page", "another machine"])
def test_a_download_that_is_not_right_is_compiled_instead(checkout, tmp_path, spoil, spoil_packed):
    assert build(checkout)
    spoil_packed(publish(checkout, tmp_path, spoil))
    assert not build(checkout, "--kept")
    assert build(checkout) and parts(checkout) == {"one"} and compiled(tmp_path) == 1


def test_a_download_of_other_sources_is_not_taken(checkout, tmp_path):
    assert build(checkout)
    packed = publish(checkout, tmp_path)
    commit(checkout, "two")
    source = subprocess.check_output([checkout / "scripts" / "rust-build.sh", "--source"], text=True).strip()
    packed.rename(packed.with_name(f"{source}-{os.uname().machine}.tar.gz"))
    assert build(checkout) and parts(checkout) == {"two"} and compiled(tmp_path) == 1


def test_without_a_download_and_without_cargo_an_install_goes_on(checkout, tmp_path, monkeypatch):
    assert build(checkout)
    commit(checkout, "two")
    bare = tmp_path / "bare"
    bare.mkdir()
    for name in ("sh", "cat", "chmod", "cp", "cut", "dirname", "find", "flock", "grep", "mkdir", "mktemp", "mv", "rm", "sed",
                 "sha256sum", "sort", "tr", "uname", "xargs"):
        (bare / name).symlink_to(shutil.which(name))
    (bare / "curl").symlink_to(tmp_path / "programs" / "curl")
    monkeypatch.setenv("PATH", str(bare))
    assert build(checkout).count("\n") == 1
    # js goes by no parts then, and not by those of the source before.
    assert not (checkout / "js" / "rust-build").exists()
