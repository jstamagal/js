"""What js puts off until it is used: the modules an import statement names,
and the methods `dataclasses` writes. `js/__init__.py` sets both up before any
other module of js loads. Every press of Tab in a shell loads this module
(`js.complete_values`), so it does not import `dataclasses`, which costs nearly
half as much as Python's own start: it is patched as it is first imported.

A Python without the two private names of `dataclasses` patched here runs js as
well, and starts it slower. One whose `_FuncBuilder` keeps the methods in other
fields fails at the first dataclass of js."""

import builtins
import os
import sys
from importlib import import_module
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader

# The packages whose imports wait, and those whose dataclasses do: js and what
# it loads itself. Anybody else's class is left as Python makes it.
IMPORTS = frozenset({
    "js", "ai", "anthropic", "anyio", "attr", "attrs", "email", "h11", "html", "http", "httpcore2", "httpx2", "jsonschema",
    "jsonschema_specifications", "markdown_it", "openai", "pygments", "referencing", "urllib",
})
DATACLASSES = IMPORTS | {"_colorize", "acp", "annotated_types", "asyncio", "modelsdotdev", "pydantic", "rich"}
# Packages without a compiled module that has a Python one beside it.
_PLAIN = DATACLASSES | {"collections", "concurrent", "encodings", "json", "logging", "wcwidth", "yaml"}


class _Spec(ModuleSpec):
    """A spec that knows its parent: every import statement of a module asks."""

    parent = ""


def _beside(name: str, folders) -> ModuleSpec | None:
    """The module ``name`` of a package in ``folders``, or None: what
    `PathFinder` finds after it has built and compared six file names."""
    package, _, tail = name.rpartition(".")
    for folder in folders:
        inner = f"{folder}/{tail}"
        for file, inside in (f"{inner}/__init__.py", True), (f"{inner}.py", False):
            if os.path.isfile(file):
                spec = _Spec(name, SourceFileLoader(name, file), origin=file, is_package=inside)
                spec.has_location, spec.parent = True, name if inside else package
                if inside:
                    spec.submodule_search_locations.append(inner)
                return spec
    return None


class _Everything:
    def __contains__(self, name: str) -> bool:
        return True


class LazyImports:
    """Finds js's own modules and those of the provider SDKs, and has each
    import what it names when it uses it; and finds `dataclasses`, to patch it
    (`patch_dataclasses`) once it has run. A turn uses a tenth of what an SDK's
    packages import by name, some two thousand modules for Anthropic's, and a
    `-p` run none of the screen. Python before 3.15 does not read
    `__lazy_modules__` and loads all of it.

    `ai.telemetry` loads at once: it exports a function under the name of the
    module it comes from, and loaded late the module would take the
    function's place."""

    @staticmethod
    def covers(name: str) -> bool:
        return name.partition(".")[0] in IMPORTS and name != "ai.telemetry"

    @staticmethod
    def find_spec(name, path, target=None):
        spec = _beside(name, path) if path is not None and name.partition(".")[0] in _PLAIN else None
        if name not in _LIBRARIES and not LazyImports.covers(name):
            return spec
        spec = spec or PathFinder.find_spec(name, path, target)
        if spec is None or spec.loader is None:
            return spec
        if name.startswith("js."):
            _LATE_PATTERNS(spec.loader)
        elif name.startswith("ai.") and name != "ai.providers.anthropic.protocol":
            _PLAIN_MODELS(spec.loader)  # the one left out tells the SDK's own pydantic objects by their class
        if change := _LIBRARIES.get(name):
            change(spec.loader)
        if LazyImports.covers(name):
            module = type(sys)(name)
            module.__lazy_modules__ = _Everything()
            spec.loader.create_module = lambda _spec: module
        return spec


def _then(change):
    """Has ``change`` called with the module once it has run."""
    def loaded_by(loader) -> None:
        run = loader.exec_module

        def exec_module(module):
            run(module)
            change(module)

        loader.exec_module = exec_module

    return loaded_by


def _given(library: str, by: str = "", loading: bool = False, **others):
    """Gives the module ``others`` for what it imports by those names from
    ``library``, or the module ``by`` for ``library``, by builtins of its own:
    no other module sees them. With ``loading`` only until the module has run:
    what its functions use then is ``library``."""
    made = {}

    def loaded_by(loader) -> None:
        run, over = loader.exec_module, False

        def import_(name, globals=None, locals=None, names=None, level=0):
            if name != library or over:
                return builtins.__import__(name, globals, locals, names, level)
            if by:
                return import_module(by)
            whole = not names or not others.keys() >= set(names)
            if whole not in made:
                instead = type(sys)(name)
                if whole:
                    vars(instead).update(vars(builtins.__import__(name, globals, locals, names, level)))
                vars(instead).update(others)
                made[whole] = instead
            return made[whole]

        def exec_module(module):
            nonlocal over
            module.__builtins__ = {**vars(builtins), "__import__": import_}
            run(module)
            over = loading
            if over and True in made and vars(module).get(library) is made[True]:
                setattr(module, library, sys.modules[library])

        loader.exec_module = exec_module

    return loaded_by


class _Pattern:
    """A regex that is compiled when it is first used, and only then says what
    is wrong with it."""

    def __init__(self, pattern, flags=0) -> None:
        self._given = pattern, flags

    def __getattr__(self, name):
        import re

        value = getattr(re.compile(*self._given), name)
        setattr(self, name, value)
        return value

    # Some modules take a method as they load, and call it later or not at all.
    def match(self, *given):
        return self.__getattr__("match")(*given)

    def fullmatch(self, *given):
        return self.__getattr__("fullmatch")(*given)


class _PlainDict(type):
    """The class of a `TypedDict` nobody asks for its fields."""

    def __new__(cls, name, _bases, body, **_options):
        return super().__new__(cls, name, (dict,), {"__module__": body["__module__"]})

    def __init__(cls, *_, **_options) -> None:
        pass

    def __call__(cls, *args, **fields):
        return dict(*args, **fields)


def version(name: str) -> str:
    """`importlib.metadata.version`, from the name of the package's dist-info
    directory: that module takes longer to load than all of httpx2, and reads
    the package's whole description."""
    for folder in sys.path:
        try:
            entries = os.listdir(folder or ".")
        except OSError:
            continue
        for entry in entries:
            package, _, number = entry.removesuffix(".dist-info").partition("-")
            if package == name and entry.endswith(".dist-info") and number.replace(".", "").isdecimal():
                return number
    from importlib import metadata

    return metadata.version(name)


def _all_providers(base) -> None:
    """A provider class enters `ai`'s registry as it is made: all are, each
    module loaded, before the registry is read."""
    find = base.Provider.from_id.__func__

    def from_id(cls, known_id, **given):
        from ai import providers

        for name in providers.__all__:
            getattr(providers, name)
        return find(cls, known_id, **given)

    base.Provider.from_id = classmethod(from_id)


def _defer_models(pydantic_main) -> None:
    # Pydantic builds a model's validator as it is first used.
    pydantic_main.BaseModel.model_config["defer_build"] = True


# So many objects of a dataclass are filled in without its `__init__`: compiling
# that takes as long as filling in a hundred, and most classes make fewer.
_INITS_BY_HAND = 100


def _init(cls):
    """What the `__init__` of dataclass ``cls`` does to an object, as a
    function that returns False, and has done nothing, for arguments that one
    refuses; None for a class with an `InitVar`."""
    from dataclasses import _FIELD, _FIELD_INITVAR, MISSING

    fields = cls.__dataclass_fields__.values()
    if any(field._field_type is _FIELD_INITVAR for field in fields):
        return None
    fields = [field for field in fields if field._field_type is _FIELD]
    places = [field.name for field in fields if field.init and not field.kw_only]
    takes = {field.name for field in fields if field.init}
    needs = {field.name for field in fields if field.init and field.default is field.default_factory}
    params, then = cls.__dataclass_params__, hasattr(cls, "__post_init__")
    factories = {field.name: field.default_factory for field in fields if field.default_factory is not MISSING}
    # What is set, in the order of the fields.
    stock = {field.name: field.default for field in fields
             if field.init or field.name in factories or params.slots and field.default is not MISSING}
    put = object.__setattr__ if params.frozen else setattr
    plain = (not params.slots and (params.frozen or cls.__setattr__ is object.__setattr__)
             and not any(hasattr(type(getattr(cls, name, None)), "__set__") for name in stock))

    def init(self, args, named) -> bool:
        given = dict(zip(places, args)) | named if args else named
        if len(given) != len(args) + len(named) or not (needs.issubset(given) and takes.issuperset(given)):
            return False
        values = stock | given
        for name in factories:
            if name not in given:
                values[name] = factories[name]()
        if plain and type(self) is cls:
            self.__dict__.update(values)
        else:
            for name in values:
                put(self, name, values[name])
        if then:
            self.__post_init__()
        return True

    return init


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
        left, init = _INITS_BY_HAND if name == "__init__" else 0, None

        def method(self, /, *args, **kwargs):
            nonlocal compiled, left, init
            if left:
                init = init or _init(cls)
                left = left - 1 if init else 0
                if init and init(self, args, kwargs):
                    return None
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

    def _get_type_from_annotation(annotation, cls):
        if ("ClassVar" not in annotation and "InitVar" not in annotation and "KW_ONLY" not in annotation
                and LazyImports.covers(cls.__module__)):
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


# The libraries a start loads that take long over what no run of js needs, and
# what is changed as each loads.
_LATE_PATTERNS = _given("re", loading=True, compile=_Pattern)
_PLAIN_MODELS = _given("pydantic", by="js.plain_models")
_LIBRARIES = {
    "ai.providers.base": _then(_all_providers),
    "dataclasses": _then(patch_dataclasses),
    "httpcore2": _given("importlib.metadata", version=version),
    "httpx2.__version__": _given("importlib.metadata", version=version),
    "pydantic.main": _then(_defer_models),
    # It asks every installed package whether it has a plugin for pydantic.
    "pydantic.plugin._loader": _given("importlib.metadata", entry_points=lambda **_: ()),
    # Its hundred TypedDicts are for type checkers.
    "pydantic_core.core_schema": _given("typing", TypedDict=_PlainDict("TypedDict", (), {"__module__": "typing"})),
    **dict.fromkeys(("encodings.idna", "fractions", "http.cookiejar", "httpx2._multipart", "logging", "textwrap",
                     "yaml.constructor", "yaml.reader", "yaml.resolver"), _LATE_PATTERNS),
}


def set_up() -> None:
    sys.meta_path.insert(0, LazyImports)
    if loaded := sys.modules.get("dataclasses"):
        patch_dataclasses(loaded)
