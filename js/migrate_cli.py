"""`js migrate [DIR] [--dry-run] [--revert]`: the command line of
`js.home_migrate`. Without DIR it migrates the home; DIR names a project
directory, or its `.js/`, whose `.js/` is migrated instead."""
from __future__ import annotations

from pathlib import Path

from . import home_migrate, messages as msgs, paths


def parser() -> msgs.ArgumentParser:
    p = msgs.ArgumentParser(prog="js migrate", description=msgs.MIGRATE_DESCRIPTION.words())
    p.add_argument("layer", nargs="?", metavar="DIR", help=msgs.MIGRATE_OPT_LAYER.words())
    p.add_argument("-n", "--dry-run", action="store_true", help=msgs.MIGRATE_OPT_DRY_RUN.words())
    p.add_argument("--revert", action="store_true", help=msgs.MIGRATE_OPT_REVERT.words())
    return p


def layer_of(directory: str | None) -> home_migrate.Layer | None:
    """The layer ``directory`` names: the home when it is None or is the home,
    else the `.js/` it is or holds; None when it holds none."""
    home = paths.home()
    if directory is None:
        return home_migrate.Layer(home, True)
    chosen = Path(directory).expanduser().resolve(strict=False)
    layer = chosen if chosen.name == ".js" else chosen / ".js"
    if home in (chosen, layer.resolve(strict=False)):
        return home_migrate.Layer(home, True)
    return home_migrate.Layer(layer, False) if layer.is_dir() and not layer.is_symlink() else None


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    layer = layer_of(args.layer)
    if layer is None:
        msgs.warn(msgs.FAILED, error=msgs.MIGRATE_NOT_A_LAYER.text(directory=args.layer))
        return 2
    if args.revert:
        return home_migrate.revert(layer, dry_run=args.dry_run)
    return home_migrate.run(layer, dry_run=args.dry_run)
