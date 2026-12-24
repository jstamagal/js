"""What js puts off until it is used: the modules an import statement names,
and the methods `dataclasses` writes. `js/__init__.py` sets both up before any
other module of js loads."""

import copy
import dataclasses
import sys
from importlib.machinery import PathFinder


class _Everything:
    def __contains__(self, _name: str) -> bool:
        return True


class LazyImports:
    """Finds js's own modules and those of the provider SDKs, and has each
    import what it names when it uses it. A turn uses a tenth of what an SDK's
    packages import by name, some two thousand modules for Anthropic's, and a
    `-p` run none of the screen. Python before 3.15 does not read
    `__lazy_modules__` and loads all of it. In `ai` only the package itself is
    lazy: the modules below it register providers as they load."""

    @staticmethod
    def find_spec(name, path, target=None):
        if name != "ai" and name.partition(".")[0] not in ("openai", "anthropic", "js"):
            return None
        spec = PathFinder.find_spec(name, path, target)
        if spec is not None and spec.loader is not None:
            module = type(sys)(name)
            module.__lazy_modules__ = _Everything()
            spec.loader.create_module = lambda _spec: module
        return spec


def dataclass_methods(builder) -> None:
    """Has ``builder``, the `dataclasses` class that compiles a dataclass's
    methods from source text, compile each at its first call. All six of a
    frozen class take three million instructions, and most are never called:
    a run compares, hashes and prints objects of few of its classes. Two
    threads at a method's first call both compile it, to the same end."""
    compile_methods = builder.add_fns_to_class

    def add_fns_to_class(self, cls):
        # A class with slots is made a second time, from the finished methods.
        if cls.__dataclass_params__.slots or any(name in vars(cls) for name in self.overwrite_errors):
            compile_methods(self, cls)
            return
        for name, source in zip(self.names, self.src):
            if name not in vars(cls) or name in self.unconditional_adds:
                setattr(cls, name, _at_first_call(self, cls, name, source))

    def _at_first_call(methods, cls, name, source):
        def method(self, /, *args, **kwargs):
            one = copy.copy(methods)
            one.names, one.src, one.unconditional_adds = [name], [source], {name: True}
            compile_methods(one, cls)
            return vars(cls)[name](self, *args, **kwargs)

        method.__name__, method.__qualname__ = name, f"{cls.__qualname__}.{name}"
        return method

    builder.add_fns_to_class = add_fns_to_class


def set_up() -> None:
    sys.meta_path.insert(0, LazyImports)
    # Python 3.12 has no such class and compiles every method at once.
    if builder := getattr(dataclasses, "_FuncBuilder", None):
        dataclass_methods(builder)
