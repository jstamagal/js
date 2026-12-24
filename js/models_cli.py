"""`js models [WORD...]`: the models the logins here list, and `js models
names`: what each short name (`js.model_roles`) means right now."""
from __future__ import annotations

import argparse

from . import (
    cli,
    command_line,
    config,
    listings,
    logins,
    messages as msgs,
    model_roles,
    providers,
    routing,
    run_assembly,
)


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js models", allow_abbrev=False, description=msgs.MODELS_DESCRIPTION.words())
    p.add_argument("words", nargs="*", metavar="WORD", help=msgs.MODELS_OPT_WORD.words())
    p.add_argument("--json", action="store_true", help=msgs.MODELS_OPT_JSON.words())
    command_line.borrow(p, "extras", "presets", "no_local_config", "no_global_config")
    p.set_defaults(debug=False)
    return p


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    sources = cli.invocation_sources(args)
    config.set_invocation(sources)

    def settled() -> config.Config:
        return run_assembly.from_env(None, save_session=False, sources=sources)

    if args.words != ["names"]:
        return listings.run_models(args.words, args.json, settled)
    try:
        asks = routing.asks_of(settled())
    except Exception:  # noqa: BLE001 - with no settled run a name still means what the logins have
        asks = ()
    return _names(asks, as_json=args.json)


def _names(asks: tuple[routing.Ask, ...], *, as_json: bool) -> int:
    """Each short name with the model a run started now takes for it, and the
    next two it would take without that one."""
    here = routing.resolve(asks).provider_id
    rows = []
    for name in model_roles.SHORT_NAMES:
        found = _models(name, asks, here)
        rows.append({"name": name, "model": found[0] if found else None, "next": found[1:3]})
    if as_json:
        return listings.print_json({"names": rows})
    width = max(map(len, model_roles.SHORT_NAMES))
    for row in rows:
        line = msgs.MODELS_NAME if row["next"] else msgs.MODELS_NAME_ONLY if row["model"] else msgs.MODELS_NAME_NOWHERE
        print(line.text(name=row["name"].ljust(width), model=row["model"], next=", ".join(row["next"])))
    return 0


def _models(name: str, asks: tuple[routing.Ask, ...], here: str | None) -> list[str]:
    """The models of ``name`` in order for a run whose own route is on ``here``."""
    route = routing.resolve((*asks, routing.Ask("--model flag", model=name)))
    if not route.model:
        return []
    model = providers.qualified_model_id(route.provider_id, route.model)
    if route.pick is not None:
        # MODEL_ROLES sets the name: what its role goes on to.
        after = list(model_roles.entries(route.pick.role, asks[0].roles if asks else None))
        return [model, *after[after.index(route.pick.entry) + 1:]]
    after = model_roles.short_models(name, logins.load_model_cache(), here)
    return [model, *(one for one in after if one != model)]
