"""`js say [TARGET] TEXT`: a message to a running main agent or one of its
subagents (`js.board_cli.say_main`)."""
from __future__ import annotations

from .board_cli import say_main as main, say_parser as parser

__all__ = ["main", "parser"]
