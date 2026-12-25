"""The program behind the kernel tool: one IPython shell that js sends cells to.

    python -P kernel_process.py TOOLBOX_SOURCE

Its stdin is one end of a socket pair js holds the other end of. Each line on
it is a JSON object:

    from js     {"cell": code}                    run it
                {"ask": name, "args": [...]}      call a function of toolbox_source.py
                {"reply": n, ...}                 the answer to call n
    to js       {"begin": pid}                    the cell or question runs, and SIGINT stops it
                {"call": n, "picture": base64, "mime": type}
                {"call": n, "tool": name, "args": [...], "kwargs": {...}}
                                                  answered by "value" and "pictures", or by "error"
                {"done": true, "error": traceback or "", "value": ..., "names": {...}}

js sends one cell or question at a time. What a cell prints goes to stdout,
its subprocesses' output included. The js package is not importable here: a
jailed kernel sees this file and TOOLBOX_SOURCE only.
"""

import asyncio
import base64
import contextlib
import contextvars
import ctypes
import faulthandler
import functools
import importlib.machinery
import importlib.util
import inspect
import io
import itertools
import json
import os
import resource
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import warnings
import weakref
from concurrent.futures import Future

PICTURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff", "image/gif": b"GIF8", "image/webp": b"RIFF"}
# What the namespace holds before the first cell.
NOT_THE_AGENTS = {"In", "Out", "get_ipython", "exit", "quit", "open", "tools"}
# Of each function and class once: the names go to js after every cell.
SIGNATURES = weakref.WeakKeyDictionary()


def guard(js: socket.socket) -> None:
    """Fork the kernel, which returns, and stay its parent: kill it once js
    closes its end of ``js`` or is gone, end all it started with it, those in
    sessions of their own too, and exit the way it did."""
    set_child_subreaper, set_parent_death_signal = 36, 1
    prctl = ctypes.CDLL(None).prctl
    prctl(set_child_subreaper, 1, 0, 0, 0)
    prctl(set_parent_death_signal, 0, 0, 0, 0)   # bwrap's, which would leave the kernel running
    kernel = os.fork()
    if not kernel:
        os.setsid()
        return
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (1, 2):
        os.dup2(null, fd)

    def follow_js() -> None:
        closed = select.poll()
        closed.register(js, 0)
        closed.poll()
        with contextlib.suppress(ProcessLookupError):
            os.kill(kernel, signal.SIGKILL)

    threading.Thread(target=follow_js, daemon=True).start()
    while True:
        ended, status = os.waitpid(-1, 0)   # an orphan's end too
        if ended == kernel:
            break
    deadline = time.monotonic() + 2
    with contextlib.suppress(ChildProcessError):
        while time.monotonic() < deadline:
            for pid in descendants(os.getpid()):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
            time.sleep(0.005)
    status = os.waitstatus_to_exitcode(status)
    if status < 0:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        with contextlib.suppress(OSError):   # SIGKILL has no handler
            signal.signal(-status, signal.SIG_DFL)
        os.kill(os.getpid(), -status)
    os._exit(status)


def descendants(root: int) -> list[int]:
    """The processes below ``root``, its children first."""
    children = {}
    for pid in filter(str.isdecimal, os.listdir("/proc")):
        with contextlib.suppress(OSError), open(f"/proc/{pid}/stat", "rb") as file:
            children.setdefault(int(file.read().rpartition(b")")[2].split()[1]), []).append(int(pid))
    found = [root]
    for pid in found:
        found += children.get(pid, ())
    return found[1:]


class ToolError(Exception):
    """The js tool refused the call or failed. The message is the ERROR text
    the same call gives the model."""


class Tools:
    """`tools.NAME(...)` calls the js tool NAME and returns its result.

    Keyword arguments are the tool's parameters; positional ones fill them in
    the order its schema lists them. `tools.call(NAME, ...)` does the same,
    and `tools.names()` lists the tools there are."""

    ToolError = ToolError

    def __init__(self, kernel):
        self._kernel = kernel

    def call(self, name, /, *args, **kwargs):
        reply = self._kernel.ask_js({"tool": name, "args": args, "kwargs": kwargs})
        for picture in reply.get("pictures", ()):
            self._kernel.show(picture)
        if "error" in reply:
            raise ToolError(reply["error"])
        return reply["value"]

    def names(self):
        return self.call("")

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args, **kwargs):
            return self.call(name, *args, **kwargs)

        return call

    def __dir__(self):
        return [*self.names(), "ToolError", "call", "names"]

    def __repr__(self):
        return "<js tools: tools.NAME(...) calls one, tools.names() lists them>"


class Kernel:
    def __init__(self, js: socket.socket) -> None:
        self.js = js
        self.pid = os.getpid()    # a process a cell forks has another
        self.loop = asyncio.new_event_loop()
        # One context for all cells, so a ContextVar one sets is set in the next.
        self.context = contextvars.copy_context()
        self.shell = None
        self.toolbox = None
        self.task = None          # the running cell or question
        self.error = ""           # its traceback
        self.shown = set()        # the pictures it showed
        self.calls = itertools.count(1)
        self.asked = {}           # the tool calls js has not answered: number -> Future
        self.lock = threading.Lock()
        self.sending = False      # the main thread is writing to js
        self.interrupted = False  # a SIGINT came meanwhile
        self.out = os.dup(1)      # the pipe js reads what is printed from
        self.streams = {}

    def open_streams(self) -> None:
        """Have stdout and stderr go to js, whatever a cell did to them."""
        for fd, name in ((1, "stdout"), (2, "stderr")):
            os.dup2(self.out, fd)
            if name not in self.streams or self.streams[name].closed:
                self.streams[name] = open(fd, "w", buffering=1, encoding="utf-8",  # noqa: SIM115 - it stays open
                                          errors="backslashreplace", closefd=False)
            setattr(sys, name, self.streams[name])

    # --- js ------------------------------------------------------------------

    def send(self, message: dict) -> None:
        """Write ``message`` to js. An interrupt waits until it is whole."""
        if os.getpid() != self.pid:
            raise RuntimeError("a forked process cannot reach js: hand its result to the cell")
        line = json.dumps(message, default=str).encode() + b"\n"
        main = threading.current_thread() is threading.main_thread()
        self.sending = main or self.sending
        try:
            with self.lock:
                self.js.sendall(line)
        finally:
            if main:
                self.sending = False
                if self.interrupted:
                    self.interrupted = False
                    raise KeyboardInterrupt

    def listen(self) -> None:
        """Read what js sends, on a thread of its own: a cell that waits for
        a tool call holds the loop."""
        with self.js.makefile("rb", buffering=1 << 20) as lines:
            for line in lines:
                message = json.loads(line)
                if "reply" in message:
                    waiting = self.asked.pop(message["reply"], None)
                    if waiting is not None:
                        waiting.set_result(message)
                else:
                    self.loop.call_soon_threadsafe(self.begin, message)

    def ask_js(self, call: dict) -> dict:
        """js's answer to ``call``, which a cell or any of its threads made."""
        number, answer = next(self.calls), Future()
        self.asked[number] = answer
        self.send({"call": number, **call})
        return answer.result()

    # --- cells ---------------------------------------------------------------

    def begin(self, message: dict) -> None:
        self.task = self.loop.create_task(self.answer(message), context=self.context)
        self.task.add_done_callback(functools.partial(self.end, message))

    async def answer(self, message: dict):
        """Run the cell or answer the question; the question's value."""
        signal.signal(signal.SIGINT, self.interrupt)   # a cell can have set its own
        self.send({"begin": self.pid})
        self.open_streams()
        if "cell" in message:
            return await self.run(message["cell"])
        with contextlib.redirect_stdout(io.StringIO()):   # what a saved file prints as it loads
            return getattr(self.toolbox, message["ask"])(*message["args"], self.shell.user_ns)

    async def run(self, code: str) -> None:
        shell, problem = self.shell, None
        try:
            source = shell.transform_cell(code)
        except Exception:  # noqa: BLE001 - run_cell_async shows it
            source, problem = code, sys.exc_info()
        result = await shell.run_cell_async(code, store_history=True, transformed_cell=source,
                                            preprocessing_exc_tuple=problem)
        # matplotlib hands over its figures here.
        shell.events.trigger("post_execute")
        shell.events.trigger("post_run_cell", result)
        if os.getpid() != self.pid:   # the cell forked, and its child ran on to here
            sys.stdout.flush()
            os._exit(0)
        if not (result.success or self.error):
            self.error = repr(result.error_before_exec or result.error_in_exec)

    def end(self, message: dict, task) -> None:
        """Tell js that the cell is over, once all it printed is written."""
        self.task = None
        value = None
        try:
            value = task.result()
        except BaseException as exc:  # noqa: BLE001 - raised outside the cell's own code
            stopped = isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
            self.error = "KeyboardInterrupt" if stopped else traceback.format_exc()
            if "cell" in message:
                self.open_streams()
                print(self.error)
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):   # a cell can close or replace them
                stream.flush()
        self.send({"done": True, "error": self.error, "value": value, "names": self.names()})
        self.error = ""
        self.shown.clear()

    def names(self) -> dict:
        """What the cells have defined: each name, and a function's or class's
        with its signature."""
        names = {}
        # A copy: a cell's thread may bind names meanwhile.
        for name, value in list(self.shell.user_ns.items()):
            if name.startswith("_") or name in NOT_THE_AGENTS:
                continue
            names[name] = ""
            if ((inspect.isfunction(value) or inspect.isclass(value))
                    and getattr(value, "__module__", None) in (None, "__main__")):
                try:
                    names[name] = name + signature(value)
                except Exception:  # noqa: BLE001 - it may evaluate the annotations, and any may raise
                    names[name] = name + "(...)"
        return names

    def interrupt(self, _signum, _frame) -> None:
        """SIGINT stops the running cell: a KeyboardInterrupt in what runs,
        or, while the cell awaits, its cancellation there."""
        if self.task is None:
            return
        if self.sending:
            self.interrupted = True
        elif asyncio.current_task(self.loop) is None:
            self.loop.call_soon_threadsafe(self.task.cancel, "interrupted")
        else:
            raise KeyboardInterrupt

    def serve(self) -> None:
        while True:
            try:
                self.loop.run_forever()
            except (KeyboardInterrupt, SystemExit):
                # From a task a cell started, which the cell may wait for.
                if self.task is not None:
                    self.task.cancel("interrupted")

    # --- what a cell shows ---------------------------------------------------

    def show(self, data: dict) -> None:
        """Hand js the picture in ``data``, a displayed object by MIME type,
        once a cell, or print its text."""
        for mime in PICTURES:
            if mime not in data:
                continue
            picture = data[mime] if isinstance(data[mime], str) else base64.b64encode(data[mime]).decode()
            if picture not in self.shown:
                self.shown.add(picture)
                sys.stdout.flush()
                sys.stderr.flush()
                # Waited for: js names the file where the output stands now.
                self.ask_js({"picture": picture, "mime": mime})
            return
        if "text/plain" in data:
            print(data["text/plain"])


def signature(value) -> str:
    """That of a function or class, cut in the middle when a default makes it long."""
    if value not in SIGNATURES:
        whole = str(inspect.signature(value))
        SIGNATURES[value] = whole if len(whole) <= 300 else f"{whole[:200]} ... {whole[-100:]}"
    return SIGNATURES[value]


def picture_of(data: bytes) -> dict | None:
    """An image file's bytes by their MIME type."""
    return next(({mime: data} for mime, magic in PICTURES.items()
                 if data.startswith(magic) and (magic != b"RIFF" or data[8:12] == b"WEBP")), None)


class InlineFigures:
    """The import hook that has matplotlib draw into the cell's result."""

    @staticmethod
    def find_spec(name, path=None, target=None):
        if name != "matplotlib":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path, target)
        if spec is not None and spec.loader is not None:
            load = spec.loader.exec_module

            def exec_module(module):
                load(module)
                module.rcParams["backend"] = "module://matplotlib_inline.backend_inline"

            spec.loader.exec_module = exec_module
        return spec


def make_shell(kernel: Kernel):
    from IPython.core.displayhook import DisplayHook
    from IPython.core.displaypub import DisplayPublisher
    from IPython.core.interactiveshell import InteractiveShell
    from traitlets.config import Config

    class Hook(DisplayHook):
        """Shows a cell's last value."""

        def write_output_prompt(self):
            pass

        def write_format_data(self, format_dict, md_dict=None):
            kernel.show(format_dict)

        def log_output(self, format_dict):
            pass

        def finish_displayhook(self):
            self._is_active = False

    class Publisher(DisplayPublisher):
        """Shows what `display()` is given."""

        def publish(self, data, metadata=None, **_):
            kernel.show(data)

        def clear_output(self, wait=False):
            pass

    class Shell(InteractiveShell):
        displayhook_class = Hook
        display_pub_class = Publisher

        def _get_exc_info(self, exc_tuple=None):
            """A traceback up to where the cell's code calls or is stopped by this file."""
            info = super()._get_exc_info(exc_tuple)
            frame = info[2]
            while frame is not None and frame.tb_next is not None:
                if frame.tb_next.tb_frame.f_code.co_filename == __file__:
                    frame.tb_next = None
                frame = frame.tb_next
            return info

        def _showtraceback(self, etype, evalue, stb):
            text = self.InteractiveTB.stb2text(stb)
            kernel.error = kernel.error or text
            kernel.open_streams()
            print(text)

        def system(self, cmd):
            """`!cmd`: its output is the cell's, and a failure says its status."""
            sys.stdout.flush()
            sys.stderr.flush()
            status = subprocess.call(self.var_expand(cmd, depth=1), shell=True, executable=os.environ.get("SHELL"))
            self.user_ns["_exit_code"] = status = status if status >= 0 else 128 - status
            if status:
                print(f"[exit {status}]")

        def ask_exit(self):
            raise SystemExit

        def enable_gui(self, gui=None):
            """`%matplotlib` and `%pylab` call it. Figures need no event loop here."""

    def page(_shell, data, **_):
        kernel.show(data if isinstance(data, dict) else {"text/plain": data})

    config = Config()
    config.HistoryManager.enabled = False   # its database; `In` is kept
    shell = Shell.instance(config=config, colors="nocolor", warn_venv=False)
    shell.set_hook("show_in_pager", page)
    shell.display_formatter.mimebundle_formatter.for_type(bytes, picture_of)
    return shell


def main() -> None:
    js = socket.socket(fileno=os.dup(0))
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    guard(js)
    # A crash names the cell's line; the C stack says nothing to a model.
    faulthandler.enable(all_threads=False, **({"c_stack": False} if sys.version_info >= (3, 14) else {}))
    kernel = Kernel(js)
    kernel.open_streams()
    asyncio.set_event_loop(kernel.loop)
    threading.Thread(target=kernel.listen, daemon=True).start()

    warnings.filterwarnings("ignore", module=r"IPython\.paths")   # a ~/.ipython it cannot write
    kernel.shell = make_shell(kernel)
    spec = importlib.util.spec_from_file_location("js_toolbox_source", sys.argv[1])
    kernel.toolbox = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kernel.toolbox)
    kernel.toolbox.install(kernel.shell)
    kernel.shell.user_ns["tools"] = Tools(kernel)
    sys.meta_path.insert(0, InlineFigures)
    warnings.filterwarnings("ignore", message="To exit:")
    sys.path.insert(0, "")
    sys.argv = [""]
    kernel.serve()


if __name__ == "__main__":
    main()
