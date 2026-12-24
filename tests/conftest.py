"""Keep offline tests and their subprocesses out of the invoking user's profile,
and keep the models.dev catalog local."""

import asyncio
import contextvars
import fcntl
import gc
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from js import (
    jail,
    logins,
    model_catalog,
    model_metadata,
    observer,
    opencode_go_prices,
    paths,
    supervisor,
)

# A shell's background job starts with ^C ignored, and so would each js a test interrupts.
if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)

# js leaves what it has made by the end of its start out of garbage collection
# for the life of its process (`js.loading`). In this one more tests follow,
# and what they look for a collection to free would be left out with it.
gc.freeze = lambda: None

# Up to this many named test files run in one process.
SERIAL_FILES_MAX = 8
ROOT = Path(__file__).resolve().parents[1]
_suite_turn = pytest.StashKey[int]()


def parallel_workers():
    """A quarter of the CPU threads: several agents test on one machine, next
    to its owner."""
    return max(2, (os.cpu_count() or 2) // 4)


def pytest_xdist_auto_num_workers(config):
    """How many processes `-n auto` (the default) and `-n logical` start:
    none beside pytest itself for a few named files, whose workers would cost
    more to start than the tests take."""
    named = {arg.split("::")[0] for arg in config.args}
    if len(named) <= SERIAL_FILES_MAX and all(name.endswith(".py") for name in named):
        return 0
    return parallel_workers()


def _wait_for_turn(path):
    """Hold the machine's one turn at a parallel run; closing the descriptor
    this returns, or dying, gives it up."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another parallel test run is going on this machine; this one starts when it ends. "
              "`just test FILE` does not wait.", file=sys.stderr, flush=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def pytest_configure(config):
    """Parallel runs take turns, whichever checkout they are in."""
    if not config.option.numprocesses or config.option.collectonly or "PYTEST_XDIST_WORKER" in os.environ:
        return
    config.stash[_suite_turn] = _wait_for_turn(Path(tempfile.gettempdir()) / f"js-tests-{os.getuid()}.lock")
    os.nice(10)


def pytest_unconfigure(config):
    if _suite_turn in config.stash:
        os.close(config.stash[_suite_turn])
        del config.stash[_suite_turn]


@pytest.fixture(autouse=True)
def isolated_user_profile(monkeypatch, tmp_path):
    # `cli.main` fills unset names from a .env into os.environ for the rest
    # of the process, as a run should; each test ends with the environment
    # it started with.
    environ = dict(os.environ)
    # Clear XDG overrides rather than fixing them to this HOME: individual
    # tests deliberately replace HOME again and expect the default layout.
    # Tests of explicit XDG configuration can still set their own overrides.
    # Playwright resolves its browser cache from HOME; keep pointing at the
    # real download so the browser_probe tests still find chromium.
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        real_cache = os.path.join(os.path.expanduser("~"), ".cache", "ms-playwright")
        if os.path.isdir(real_cache):
            monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", real_cache)
    # rustup's proxies (cargo, rust-analyzer) find their toolchains from HOME
    # the same way; keep them on the real install.
    real_rustup = os.path.join(os.path.expanduser("~"), ".rustup")
    if "RUSTUP_HOME" not in os.environ and os.path.isdir(real_rustup):
        monkeypatch.setenv("RUSTUP_HOME", real_rustup)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_DIRS",
        "XDG_DATA_DIRS",
    ):
        monkeypatch.delenv(name, raising=False)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    for name in tuple(os.environ):
        if name.startswith(("JS_", "TYPESAFE_")):
            monkeypatch.delenv(name, raising=False)
    # A test that points the login store at its own directory leaves that
    # override behind for the next test on its worker; each test starts on
    # the store under this HOME.
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", None)
    monkeypatch.setattr(paths, "_HOME", None)
    monkeypatch.setattr(paths, "_ISOLATE", None)
    # A command line one test ran must not shape the next test's settings.
    from js import config as _config

    _config.set_invocation(_config.InvocationSources())
    # `js -C` puts the whole process in a jail; one test's jail must not
    # confine the next test's tools.
    yield
    jail.leave()
    os.environ.clear()
    os.environ.update(environ)

@pytest.fixture(scope="session", autouse=True)
def sessions_binary():
    """The `js-sessions` and `js-term` binaries (rust/), built once per run:
    js lists, searches and picks sessions through the one and runs terminal
    sessions on the other. cargo does nothing when they are current; workers
    that start together wait on cargo's own build lock. js-term's Ghostty
    core builds with the Zig scripts/ghostty-zig.sh provides.

    A linked worktree whose rust/ is the main checkout's builds there and
    copies the binaries, so ten worktrees cost one build."""
    from js import session_binary

    builder = _rust_checkout(ROOT)
    zig = subprocess.run([str(ROOT / "scripts" / "ghostty-zig.sh")], check=True,
                         capture_output=True, text=True).stdout.strip()
    subprocess.run(["cargo", "build", "--release", "--locked", "--quiet", "--jobs", str(parallel_workers()),
                    "--manifest-path", str(builder / "rust" / "Cargo.toml")], check=True,
                   env={**os.environ, "PATH": f"{zig}:{os.environ.get('PATH', '')}"})
    if builder != ROOT:
        _copy_binaries(builder, ROOT)
    return session_binary.binary()


def _rust_checkout(root):
    """The checkout that builds `root`'s Rust: the main one when `root` is a
    linked worktree with the same rust/, committed and clean in both."""
    def git(where, *args):
        done = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else None

    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None or Path(common).name != ".git" or Path(common).parent == root:
        return root
    main = Path(common).parent
    committed = git(root, "rev-parse", "HEAD:rust")
    same = committed is not None and committed == git(main, "rev-parse", "HEAD:rust")
    clean = all(git(where, "status", "--porcelain", "--", "rust") == "" for where in (root, main))
    return main if same and clean else root


def _copy_binaries(source, target):
    """Put `source`'s release binaries in `target`, each replaced in one step:
    another worker may be running the one that is there."""
    built = target / "rust" / "target" / "release"
    built.mkdir(parents=True, exist_ok=True)
    for name in ("js-sessions", "js-term"):
        new, old = source / "rust" / "target" / "release" / name, built / name
        if old.exists() and (old.stat().st_mtime_ns, old.stat().st_size) == (
                new.stat().st_mtime_ns, new.stat().st_size):
            continue
        partial = built / f".{name}.{os.getpid()}"
        shutil.copy2(new, partial)
        partial.replace(old)


@pytest.fixture(scope="session")
def _worker_cache_home(tmp_path_factory):
    """A cache home shared by one worker's tests, seeded from the invoking
    user's fontconfig cache. Copied, so the user's cache is only read."""
    root = tmp_path_factory.mktemp("cache-home")
    real_fonts = os.path.join(os.path.expanduser("~"), ".cache", "fontconfig")
    if os.path.isdir(real_fonts):
        shutil.copytree(real_fonts, root / "fontconfig", symlinks=True)
    return root


@pytest.fixture
def chromium_cache(monkeypatch, _worker_cache_home):
    """Chromium started in a fresh HOME rebuilds the fontconfig cache before it
    opens a page. XDG_CACHE_HOME points at the worker's cache home, so a
    launch finds a warm one."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(_worker_cache_home))


@pytest.fixture(scope="session")
def fresh_model_catalog(tmp_path_factory):
    """The bundled models.dev catalog, recorded as refreshed at session start.

    Built once per worker. The bundled copy lacks the release-date table a
    refreshed catalog carries, so the table is added empty."""
    root = tmp_path_factory.mktemp("modelsdotdev")
    db = root / "modelsdotdev.sqlite"
    shutil.copyfile(model_catalog.bundled_db_path(), db)
    with closing(sqlite3.connect(db)) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS model_release_dates "
            "(full_id TEXT PRIMARY KEY, release_date TEXT NOT NULL)"
        )
        connection.commit()
    status = root / "status.json"
    return db, status, datetime.now(tz=UTC)


@pytest.fixture(scope="session")
def _worker_envctx_bin(tmp_path_factory):
    """Where one worker's envctx binary lives. Each test's fresh HOME would
    otherwise make every prompt expansion compile envctx.c again (~0.25s)."""
    return tmp_path_factory.mktemp("envctx") / "envctx.bin"


@pytest.fixture(autouse=True)
def shared_envctx_bin(monkeypatch, _worker_envctx_bin):
    monkeypatch.setenv("ENVCTX_BIN", str(_worker_envctx_bin))


@pytest.fixture(autouse=True)
def stop_signals_stay_as_they_were():
    """A test that leaves its own SIGINT, SIGTERM or SIGHUP handler behind changes
    how this worker stops: GNU `timeout` signals the whole process group, and
    a handler that turns SIGTERM into ^C makes a timed-out run read as an
    interrupt. Each test ends with the handlers it started with."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for sig, handler in before.items():
        if signal.getsignal(sig) is not handler and handler is not None:
            signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def main_model(monkeypatch):
    """js ships no model, and a run with none is refused before its first
    request, which most tests answer themselves. Each test therefore finds a
    main model in the stock settings; `no_main_model` takes it out. No role
    entry an earlier test's request failed on is passed over."""
    from js import model_roles, settings

    model_roles._failed.clear()
    monkeypatch.setitem(settings.package_settings(), "MODEL", "cpa/claude-opus-5-6")


@pytest.fixture
def no_main_model(main_model, monkeypatch):
    """The stock settings as they ship: MODEL is the role `default`, unset."""
    from js import settings

    monkeypatch.setitem(settings.package_settings(), "MODEL", "default")


@pytest.fixture(autouse=True)
def no_unsaved_surface():
    """Each test starts as a new process does: no unsaved (-n) session's tool
    surface or tool list held from an earlier test."""
    from js import turn_surface

    turn_surface.forget_unsaved()
    yield
    turn_surface.forget_unsaved()


@pytest.fixture(autouse=True)
def stock_context_as_it_was():
    """Each test ends with the main agent's stock context as it found it: a
    turn run with no context of its own (`runtime.run_turn_async`) leaves its
    config, tool surface and counts on it, which the next test's REPL, on the
    same context, would take as its own. The read ledger is filled in place,
    so each test gets one of its own."""
    from js import toolkit

    context = toolkit.STOCK_CONTEXT
    saved = dict(vars(context))
    context.reads = type(context.reads)()
    yield
    vars(context).clear()
    vars(context).update(saved)


@pytest.fixture(autouse=True)
def fresh_fset(monkeypatch):
    """Each test starts with no /fset entry set, no live settings and no
    operator's store bound, colour on whatever NO_COLOR the invoking shell
    has, and the banner it ends with put back."""
    from js import fset, messages, settings

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(messages, "BANNER", messages.BANNER)
    yield
    fset.reset()
    fset.bind_settings(None)
    settings.bind_screen_settings(None)


@pytest.fixture(autouse=True)
def local_model_catalog(monkeypatch, fresh_model_catalog):
    """Every test reads the session's fresh catalog, so no lookup downloads
    models.dev. A refresh that reaches the download fails instead. The
    catalog path the models.dev package reads is reset per test, since
    model_metadata activates a database by writing it to the environment."""
    db, status_path, refreshed_at = fresh_model_catalog
    monkeypatch.setattr(paths, "model_catalog_db_path", lambda: db)
    monkeypatch.setattr(paths, "model_catalog_status_path", lambda: status_path)
    monkeypatch.setenv(model_catalog.modelsdotdev_data.DATABASE_PATH_ENV, str(db))
    if not status_path.exists():
        model_catalog.record_refreshed(db, refreshed_at=refreshed_at)

    def no_download(source):
        raise RuntimeError(f"offline test suite: not downloading {source}")

    monkeypatch.setattr(model_catalog.modelsdotdev_sync, "_load_providers", no_download)
    monkeypatch.setattr(model_catalog, "_start_refresher", lambda module, age_max: None)
    monkeypatch.setattr(model_metadata, "_seen_db", [])
    # No settings bound by an earlier test's run (`config.from_env` binds
    # its MODEL_CATALOG_* on the module's ContextVar, which outlives the test).
    monkeypatch.setattr(model_metadata, "_policy_settings", contextvars.ContextVar("test_metadata_settings", default=None))
    # opencode-go's price list: read from the test's cache, never downloaded.
    monkeypatch.setattr(opencode_go_prices, "_http_get", lambda url, **kwargs: no_download(url))


@pytest.fixture(autouse=True)
def no_observer(monkeypatch):
    """No test's workers are audited: an observer is a js run of its own on
    a real model (`js.observer`). tests/test_observer.py puts it back."""
    monkeypatch.setattr(observer, "wanted", lambda cfg, agent: False)


@pytest.fixture(autouse=True)
def no_model_server(request, monkeypatch):
    """Offline tests reach no model server: what a route's own server says
    about its models (context window, image input) is a request that fails,
    unless the test answers it by patching ``model_metadata._request_json``.
    A server on this machine's default ports would otherwise answer for it."""
    model_metadata._served_pages.clear()
    if any(request.node.get_closest_marker(name) for name in ("ai_provider", "vision", "live")):
        return

    def unreachable(method, url, *, json_body=None):
        raise ConnectionError(f"offline test suite: not asking {method} {url}")

    monkeypatch.setattr(model_metadata, "_request_json", unreachable)


_HOME_CATALOG = {name: getattr(paths, name) for name in ("model_catalog_db_path", "model_catalog_status_path")}


@pytest.fixture
def home_model_catalog(fresh_model_catalog):
    """Put the session's catalog where a js process started in this test's
    HOME looks for it, so that process does not download models.dev either."""
    db, _status_path, refreshed_at = fresh_model_catalog
    # local_model_catalog points this process's catalog and status file at
    # the session's; the home's are the ones a js process started here reads.
    with pytest.MonkeyPatch.context() as patch:
        for name, path in _HOME_CATALOG.items():
            patch.setattr(paths, name, path)
        target = paths.model_catalog_db_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(db)
        model_catalog.record_refreshed(target, refreshed_at=refreshed_at)
    return target


@pytest.fixture(autouse=True)
def no_task_outlives_its_test():
    """The main agent's context is one object for the whole test process, and
    holds the tasks started on it."""
    yield
    if (toolkit := sys.modules.get("js.toolkit")) is not None:
        toolkit.STOCK_CONTEXT.tasks.jobs.clear()


@pytest.fixture
def loop_sup():
    """The running loop of a REPL, on a thread of its own, and its supervisor:
    the test is off it, as a slash command is on its worker thread."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    sup = supervisor.Supervisor(loop)
    supervisor.set_current(sup)

    async def end() -> None:
        left = asyncio.all_tasks() - {asyncio.current_task()}
        for task in left:
            task.cancel()
        await asyncio.gather(*left, return_exceptions=True)

    try:
        yield loop, sup
    finally:
        supervisor.set_current(None)
        asyncio.run_coroutine_threadsafe(end(), loop).result(timeout=10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


@pytest.fixture
def repl_loop(loop_sup):
    return loop_sup[0]
