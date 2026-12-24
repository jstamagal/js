"""js — personal terminal LLM harness with hacking tools."""

import sys
from importlib.machinery import PathFinder

__version__ = "0.1.0"


class _Everything:
    def __contains__(self, _name: str) -> bool:
        return True


class _LazyImports:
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


sys.meta_path.insert(0, _LazyImports)
