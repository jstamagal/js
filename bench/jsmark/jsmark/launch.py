"""How CLI Mark, Agent Mark and REPL Mark start js: its own entry point,
with what it would fetch from the internet sent to the bench's stand-ins.

    python -m jsmark.launch [js arguments]

- the search tools' hosts (serper, context7) go to the stand-in
  web service at ``JSMARK_HTTP_PORT``, the request otherwise unchanged;
- the models.dev catalog (``--refresh-model-catalog``) is read from
  ``JSMARK_MODELS_DEV`` instead of https://models.dev/api.json;
- a js that replaces itself with another (``/session`` picks a chat) starts
  this way again, or it would go on without the stand-ins.

Nothing is imported ahead of js: the search redirect wraps
``urllib.request.urlopen`` (which those tools look up when they call), and
the catalog URL is set by an import hook when js first imports the catalog
module, so a start is timed as js starts.
"""

from __future__ import annotations

import importlib.abc
import os
import sys
import urllib.parse
import urllib.request

SEARCH_HOSTS = ("google.serper.dev", "context7.com")


def _redirect_search(port: str) -> None:
    """Every urllib request to a search host goes to the stand-in: patched in
    `OpenerDirector.open`, which `urlopen` and every `build_opener` opener
    (web_search's own, which keeps its connections to abort them) go through."""
    real = urllib.request.OpenerDirector.open

    def open_(self, req, *args, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        parts = urllib.parse.urlsplit(url)
        if parts.hostname in SEARCH_HOSTS:
            moved = urllib.parse.urlunsplit(("http", f"127.0.0.1:{port}", parts.path, parts.query, ""))
            if isinstance(req, urllib.request.Request):
                req.full_url = moved
            else:
                req = moved
        return real(self, req, *args, **kwargs)

    urllib.request.OpenerDirector.open = open_


class _CatalogURL(importlib.abc.MetaPathFinder):
    """Sets the models.dev sync module's URL as it is imported."""

    target = "modelsdotdev._internal.sync"

    def __init__(self, url: str) -> None:
        self.url = url

    def find_spec(self, name, path, target=None):
        if name != self.target:
            return None
        sys.meta_path.remove(self)
        import importlib.util

        spec = importlib.util.find_spec(name)
        if spec is None or spec.loader is None:
            return spec
        loader, url = spec.loader, self.url

        class Loader(importlib.abc.Loader):
            def create_module(self, spec):
                return loader.create_module(spec)

            def exec_module(self, module):
                loader.exec_module(module)
                module.API_URL = url

        spec.loader = Loader()
        return spec


def _stay() -> None:
    real = os.execv

    def execv(path, argv):
        real(path, ["jsmark.launch" if argv[n - 1:n] == ["-m"] and word == "js" else word for n, word in enumerate(argv)])

    os.execv = execv


def main() -> int:
    _stay()
    if os.environ.get("JSMARK_HTTP_PORT"):
        _redirect_search(os.environ["JSMARK_HTTP_PORT"])
    if os.environ.get("JSMARK_MODELS_DEV"):
        import js  # noqa: F401 - its own finder goes in first, and takes the module when it stands ahead

        sys.meta_path.insert(0, _CatalogURL(os.environ["JSMARK_MODELS_DEV"]))
    sys.argv[0] = "js"
    from js.entry import main as js_main

    return js_main()


if __name__ == "__main__":
    sys.exit(main())
