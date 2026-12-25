"""What js puts off until it is used: the modules an import statement names,
and the methods `dataclasses` writes. `js/__init__.py` sets both up before any
other module of js loads. Every press of Tab in a shell loads this module
(`js.complete_values`), so it does not import `dataclasses`, which costs nearly
half as much as Python's own start: it is patched as it is first imported.

A Python without the two private names of `dataclasses` patched here runs js as
well, and starts it slower. One whose `_FuncBuilder` keeps the methods in other
fields fails at the first dataclass of js."""

import sys
from importlib.machinery import PathFinder

# The packages whose imports wait, and those whose dataclasses do: js and what
# it loads itself. Anybody else's class is left as Python makes it.
IMPORTS = frozenset({"js", "ai", "openai", "anthropic"})
DATACLASSES = IMPORTS | {
    "_colorize", "acp", "annotated_types", "anyio", "asyncio", "h11", "httpx2", "markdown_it", "modelsdotdev", "pydantic",
    "rich",
}


class _AllBut:
    def __init__(self, name: str) -> None:
        self.name = name

    def __contains__(self, name: str) -> bool:
        return name != self.name


class LazyImports:
    """Finds js's own modules and those of the provider SDKs, and has each
    import what it names when it uses it; and finds `dataclasses`, to patch it
    (`patch_dataclasses`) once it has run. A turn uses a tenth of what an SDK's
    packages import by name, some two thousand modules for Anthropic's, and a
    `-p` run none of the screen. Python before 3.15 does not read
    `__lazy_modules__` and loads all of it.

    Two things in `ai` load at once. A provider class enters `ai`'s registry
    as it is made, so `ai.providers` has all of them, each from the `provider`
    module of its package. And `ai.telemetry` exports a function under the
    name of the module it comes from: loaded late, the module would take the
    function's place."""

    AT_ONCE = ("ai.providers", "ai.telemetry")

    @staticmethod
    def covers(name: str) -> bool:
        return name.partition(".")[0] in IMPORTS and name not in LazyImports.AT_ONCE

    @staticmethod
    def find_spec(name, path, target=None):
        if name != "dataclasses" and not LazyImports.covers(name):
            return None
        spec = PathFinder.find_spec(name, path, target)
        if spec is None or spec.loader is None:
            return spec
        if name == "dataclasses":
            run = spec.loader.exec_module

            def exec_module(module):
                run(module)
                patch_dataclasses(module)

            spec.loader.exec_module = exec_module
        else:
            module = type(sys)(name)
            module.__lazy_modules__ = _AllBut(f"{name}.provider")
            spec.loader.create_module = lambda _spec: module
        return spec


def dataclass_methods(builder) -> None:
    """Has ``builder``, the `dataclasses` class that compiles a dataclass's
    methods from source text, compile each at its first call, for the classes
    of `DATACLASSES`. All six of a frozen class take three million
    instructions, and most are never called: a run compares, hashes and prints
    objects of few of its classes. Two threads at a method's first call both
    compile it, to the same end. Until that call `inspect.signature` of the
    class reads (*args, **kwargs)."""
    import copy  # `dataclasses` has loaded it

    compile_methods = builder.add_fns_to_class

    def add_fns_to_class(self, cls):
        if (cls.__module__.partition(".")[0] not in DATACLASSES
                or any(name in vars(cls) for name in self.overwrite_errors)):  # which raises
            compile_methods(self, cls)
            return
        for name, source in zip(self.names, self.src):
            if name not in vars(cls) or name in self.unconditional_adds:
                setattr(cls, name, _at_first_call(self, cls, name, source))

    def _at_first_call(methods, cls, name, source):
        params, compiled = cls.__dataclass_params__, None

        def method(self, /, *args, **kwargs):
            nonlocal compiled
            if compiled is None:
                # With slots, `dataclasses` makes a second class from ``cls``.
                owner = next(c for c in type(self).__mro__ if vars(c).get("__dataclass_params__") is params)
                one = copy.copy(methods)
                one.names, one.src, one.unconditional_adds = [name], [source], {name: True}
                if "__class__" in one.locals:
                    one.locals = {**one.locals, "__class__": owner}
                there = vars(owner)[name]
                compile_methods(one, owner)
                compiled = vars(owner)[name]
                if there is not method:   # what somebody wrapped this in stays
                    setattr(owner, name, there)
            return compiled(self, *args, **kwargs)

        method.__name__, method.__qualname__ = name, f"{cls.__qualname__}.{name}"
        return method

    builder.add_fns_to_class = add_fns_to_class


def dataclass_annotations(dataclasses, type_of) -> None:
    """Has ``type_of``, with which `dataclasses` looks up the name a field's
    annotation starts with, leave alone, in the modules with lazy imports,
    every one that does not say one of the three it looks for: the look would
    load a lazy module for its type. Any other module may know the three by
    names of its own, and is looked up."""
    marks = ("ClassVar", "InitVar", "KW_ONLY")

    def _get_type_from_annotation(annotation, cls):
        if LazyImports.covers(cls.__module__) and not any(mark in annotation for mark in marks):
            return None
        return type_of(annotation, cls)

    dataclasses._get_type_from_annotation = _get_type_from_annotation


def patch_dataclasses(dataclasses) -> None:
    # Python 3.12 has no such class and compiles every method at once.
    if builder := getattr(dataclasses, "_FuncBuilder", None):
        dataclass_methods(builder)
    # Before 3.15 it only looks at names in modules that are loaded.
    if type_of := getattr(dataclasses, "_get_type_from_annotation", None):
        dataclass_annotations(dataclasses, type_of)


def set_up() -> None:
    sys.meta_path.insert(0, LazyImports)
    if loaded := sys.modules.get("dataclasses"):
        patch_dataclasses(loaded)
