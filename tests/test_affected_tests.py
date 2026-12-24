"""scripts/affected_tests.py: which test files a change picks."""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "affected_tests", Path(__file__).resolve().parent.parent / "scripts" / "affected_tests.py")
affected_tests = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(affected_tests)

FILES = {
    "js/store.py": "LIMIT = 3\ndef _clean(x):\n    return x\ndef save(x):\n    return _clean(x)\ndef load():\n    return 1\n",
    "js/quiet.py": "def hush():\n    return 1\n",
    "js/screen.py": "from . import quiet\ndef draw():\n    return quiet.hush()\n",
    "js/engine.py": "NAME = 'js-term'\n",
    "tests/driver.py": "def drive(): pass\n",
    "tests/test_save.py": "from js import store\nstore.save(1)\n",
    "tests/test_load.py": "from js import store\nstore.load()\n",
    "tests/test_limit.py": "from js.store import LIMIT\n",
    "tests/test_screen.py": "from js import screen\nscreen.draw()\n",
    "tests/test_other.py": "from driver import drive\nsave = load = LIMIT = 1\n",
    "tests/test_engine.py": "from js import engine\nopen('defaults/hello.md')\n",
}


@pytest.mark.parametrize(("path", "old", "new", "picked"), [
    ("js/store.py", "return 1", "return 2", {"test_load"}),
    ("js/store.py", "return x", "return x + 1", {"test_save"}),  # a private helper: its caller's
    ("js/store.py", "LIMIT = 3", "LIMIT = 4", {"test_limit"}),
    ("js/store.py", "def load():\n    return 1\n", "", {"test_load"}),  # removed
    ("js/store.py", "return 1", "return 1  # why", set()),
    ("js/quiet.py", "return 1", "return 2", {"test_screen"}),  # no test names it: its user's
    ("tests/test_save.py", "1", "2", {"test_save"}),
    ("tests/driver.py", "pass", "return", {"test_other"}),
    ("rust/term/src/main.rs", None, "fn main() {}", {"test_engine"}),
    ("defaults/hello.md", None, "hi", {"test_engine"}),
    ("LICENSE", None, "MIT", set()),
])
def test_a_change_picks_the_tests_that_name_what_changed(path, old, new, picked):
    files = dict(FILES)
    before = files.get(path, "")
    files[path] = new if old is None else before.replace(old, new)
    assert files[path] != before
    tree = affected_tests.Tree(files, lambda name: files.get(name, ""))
    assert {Path(test).stem for test in affected_tests.affected(tree, {path: before})} == picked
