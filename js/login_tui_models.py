"""The model picker and the effort row of `js --login` (`js.login_tui`).

`ModelPicker` lists every model the saved logins cached, as
`provider/model`, with its context window and price where the model catalog
(`js.model_metadata`) knows them, filtered as you type and by provider;
a model id no login listed can be used as typed. `EffortPicker` is the row
of efforts a role's model runs at, from none of its own to max.
"""

from __future__ import annotations

import queue
import threading
from collections.abc import Callable, Sequence
from typing import Any

from prompt_toolkit.utils import get_cwidth

from . import messages as msgs, model_metadata, model_roles, providers, reasoning
from .login_tui_kit import (
    Body,
    Line,
    ListView,
    SearchList,
    described,
    fit,
    humanize_tokens,
    matches,
    money,
    pad,
    rpad,
    search_line,
)
from .text_layout import elide

# What the effort row offers: None leaves the effort to the EFFORT setting.
EFFORTS: tuple[str | None, ...] = (None, "off", *reasoning.EFFORT_LADDER[1:])
EFFORT_MEANINGS: dict[str | None, msgs.Message] = {
    None: msgs.LOGIN_EFFORT_MEANS_INHERIT, "off": msgs.LOGIN_EFFORT_MEANS_OFF,
    "minimal": msgs.LOGIN_EFFORT_MEANS_MINIMAL, "low": msgs.LOGIN_EFFORT_MEANS_LOW,
    "medium": msgs.LOGIN_EFFORT_MEANS_MEDIUM, "high": msgs.LOGIN_EFFORT_MEANS_HIGH,
    "xhigh": msgs.LOGIN_EFFORT_MEANS_XHIGH, "max": msgs.LOGIN_EFFORT_MEANS_MAX,
}


class ModelFacts:
    """What the catalog knows of each `provider/model`, looked up once. The
    screen asks with `peek`, which never waits: what is not known yet is
    looked up in a thread, and ``ready`` is called when it is."""

    def __init__(self, ready: Callable[[], None] = lambda: None) -> None:
        self._found: dict[str, tuple[int | None, int | None, tuple[float, float] | None, bool | None]] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._asked: set[str] = set()
        self._worker: threading.Thread | None = None
        self.ready = ready

    def peek(self, choice: str) -> tuple[int | None, int | None, tuple[float, float] | None, bool | None]:
        """`of` when it is known; else (None, None, None, None) now and the
        lookup in the background."""
        if choice in self._found:
            return self._found[choice]
        if choice not in self._asked:
            self._asked.add(choice)
            self._queue.put(choice)
            if self._worker is None:
                self._worker = threading.Thread(target=self._work, daemon=True)
                self._worker.start()
        return (None, None, None, None)

    def line(self, choice: str, room: int, *, context: int | None = None) -> Line:
        """``choice``'s facts as a description shows them (``context``: the
        window its server states): nothing while the lookup runs, then that
        the catalog has none."""
        known, output, price, images = self.peek(choice)
        context = context or known
        facts: list[str] = []
        if context:
            facts.append(msgs.LOGIN_FACT_CONTEXT.text(tokens=humanize_tokens(context)))
        if output:
            facts.append(msgs.LOGIN_FACT_OUTPUT.text(tokens=humanize_tokens(output)))
        if price:
            facts.append(msgs.LOGIN_FACT_PRICE.text(input=f"{price[0]:g}", output=f"{price[1]:g}"))
        if images:
            facts.append(msgs.LOGIN_FACT_IMAGES.text())
        if not facts and choice in self._found:
            facts.append(msgs.LOGIN_FACT_UNKNOWN.text())
        return [("plain", elide(" · ".join(facts), room))]

    def _work(self) -> None:
        while True:
            choice = self._queue.get()
            self.of(choice)
            if self._queue.empty():
                self.ready()

    def of(self, choice: str) -> tuple[int | None, int | None, tuple[float, float] | None, bool | None]:
        """(context window, output limit, (input, output) price per million
        tokens, takes images) of ``choice``; None where unknown."""
        if choice in self._found:
            return self._found[choice]
        provider_id, _slash, model = choice.partition("/")
        context = output = price = images = None
        try:
            limits = (model_metadata.cached_server_limits(model, provider_id)
                      or model_metadata.lookup_limits(model, provider_id))
            if limits is not None:
                context, output = limits.context_window, limits.max_output_tokens
            tiers = model_metadata.model_prices(model, provider_id)
            if tiers:
                price = (float(tiers[0].input or 0), float(tiers[0].output or 0))
            images = model_metadata.accepts_image_input(model)
        except Exception:  # noqa: BLE001 - the catalog only decorates the list
            pass
        self._found[choice] = (context, output, price, images)
        return self._found[choice]


def model_choices(cache: dict[str, list[str]], saved: Sequence[str] = ()) -> list[str]:
    """Every cached model as `provider/model`: the saved logins' first, each
    provider's models in the order it listed them."""
    order = [pid for pid in sorted(cache) if pid in saved] + [pid for pid in sorted(cache) if pid not in saved]
    return [f"{pid}/{model}" for pid in order for model in cache[pid]]


class ModelPicker(SearchList):
    """Pick a model for a role or a setting. ``on_pick`` gets the model as
    `-m` takes it; an id no login listed can be picked as typed. ``roles``
    says which roles hold each model, for the description."""

    def __init__(self, app: Any, title: str, on_pick: Callable[[str], None], *, current: str | None = None,
                 roles: Callable[[str], list[str]] = lambda _choice: []) -> None:
        super().__init__(app, title, on_pick)
        self.roles = roles
        self.all = model_choices(app.cache, app.saved)
        self.listed_ids = set(self.all)
        self.providers = [None, *dict.fromkeys(choice.partition("/")[0] for choice in self.all)]
        self.provider: str | None = None
        self.facts: ModelFacts = app.facts
        self.refilter()
        if current in self.listed_ids:
            self.cursor = self.rows.index(current)

    def found(self, query: str) -> list[str]:
        query = query.strip()
        self.pool = [c for c in self.all if self.provider is None or c.startswith(self.provider + "/")]
        rows = [c for c in self.pool if matches(c, query)] if query else self.pool
        # A model id no login listed goes under what matched it.
        typed = query and query not in rows and (
            " " not in query or model_roles.family_from(query) or model_roles.short_name(query))
        return [*rows, query] if typed else rows

    def pick(self, row: str) -> None:
        providers.parse_model_prefix(row)  # raises on a typed name no provider can have
        super().pick(row)

    def _pills(self, room: int) -> Line:
        out: Line = [("quiet", msgs.LOGIN_PICK_PROVIDER_PILLS.text() + " ")]
        for provider in self.providers:
            name = provider or msgs.LOGIN_PICK_ALL.text()
            out.append(("pill" if provider == self.provider else "label", f" {name} "))
            out.append(("", " "))
        return fit(out, room)

    def body(self, room: int, height: int) -> Body:
        # Only the last row can be one typed in.
        shown = len(self.rows) - bool(self.rows and self.rows[-1] not in self.listed_ids)
        head = [search_line(self.edit, room, shown=shown, total=len(self.pool),
                            placeholder=msgs.LOGIN_PICK_MODEL_PLACEHOLDER.text()), self._pills(room), []]
        if not self.rows:
            return Body(lines=[[("quiet", msgs.LOGIN_PICK_NO_MODELS.text())]], head=head)
        ctx_w, price_w = 6, 13
        name_w = max(10, room - ctx_w - price_w - 4)

        def draw(_index: int, choice: str) -> Line:
            if choice not in self.listed_ids:
                return [("label", "+ "), ("label", elide(msgs.LOGIN_PICK_TYPED.text(model=choice), room - 2))]
            context, _out, price, _images = self.facts.peek(choice)
            name = elide(choice, name_w)
            head_len = min(choice.index("/") + 1, len(name))
            return [("quiet", name[:head_len]), ("value", name[head_len:]),
                    ("", " " * (name_w - get_cwidth(name))), ("", "  "),
                    ("quiet", rpad(humanize_tokens(context), ctx_w)), ("", "  "),
                    ("money", rpad(f"${money(price[0])}/{money(price[1])}" if price else "", price_w))]

        return self.listed(self.rows, draw, head=head, foot=self._detail(room),
                           foot_title=[("value", self.rows[self.cursor])])

    def _detail(self, room: int) -> list[Line]:
        choice = self.rows[self.cursor]
        if choice not in self.listed_ids:
            return described(msgs.LOGIN_PICK_TYPED_HELP.text(model=choice), room)
        held = self.roles(choice)
        return [self.facts.line(choice, room),
                [("quiet", elide(msgs.LOGIN_FACT_ROLES.text(roles=", ".join(held)) if held
                                 else msgs.LOGIN_FACT_NO_ROLES.text(), room))]]

    def hints(self) -> str:
        return msgs.LOGIN_HINT_MODEL_PICK.text()

    def key(self, key: str, data: str = "") -> bool:
        if key not in ("tab", "s-tab"):
            return super().key(key, data)
        at = self.providers.index(self.provider)
        self.provider = self.providers[(at + (1 if key == "tab" else -1)) % len(self.providers)]
        self.refilter()
        return True


class EffortPicker(ListView):
    """The efforts a model can run at, in a row; Enter hands the one under
    the cursor (None: no effort of its own) to ``on_pick``."""

    rows = EFFORTS

    def __init__(self, app: Any, title: str, role: str, model: str, current: str | None,
                 on_pick: Callable[[str | None], None], *, inherit: str, inherit_help: str) -> None:
        super().__init__(app)
        self._title = title
        self.role = role
        self.model = model
        self.on_pick = on_pick
        self.words = {None: inherit}
        self.meanings = {None: inherit_help}
        self.cursor = EFFORTS.index(current) if current in EFFORTS else 0
        self.custom = current if current not in EFFORTS else None
        self.allowed = reasoning.supported_efforts(model.rpartition("/")[2] or model)

    def _word(self, effort: str | None) -> str:
        return self.words.get(effort, effort)

    def _meaning(self, effort: str | None) -> str:
        return self.meanings.get(effort) or EFFORT_MEANINGS[effort].text()

    def _off_ladder(self, effort: str | None) -> bool:
        """Whether the model's own efforts leave this one out."""
        return None not in (self.allowed, effort) and reasoning.ladder_stop(effort) not in self.allowed

    def body(self, room: int, height: int) -> Body:
        head: list[Line] = [[("label", self.role.upper()), ("quiet", "  →  "), ("value", self.model)]]
        if self.allowed is not None:
            ladder = [stop for stop in EFFORTS[1:] if not self._off_ladder(stop)]
            head.append([("quiet", elide(msgs.LOGIN_EFFORT_TAKES.text(efforts=", ".join(ladder)), room))])
        head.append([])
        word_w = max(get_cwidth(self._word(effort)) for effort in EFFORTS) + 3

        def draw(_index: int, effort: str | None) -> Line:
            return [("quiet" if self._off_ladder(effort) else "value", pad(self._word(effort), word_w)),
                    ("quiet", elide(self._meaning(effort), room - word_w))]

        effort = EFFORTS[self.cursor]
        extra: list[Line] = []
        if self.custom:
            extra.append([("quiet", msgs.LOGIN_EFFORT_CUSTOM.text(effort=self.custom))])
        if self._off_ladder(effort):
            nearest = reasoning.translate_effort(effort, self.allowed)
            extra.append([("money", elide(msgs.LOGIN_EFFORT_NEAREST.text(effort=effort, nearest=nearest), room))])
        return self.listed(EFFORTS, draw, head=head, foot=described(self._meaning(effort), room, extra),
                           foot_title=[("value", self._word(effort))])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_EFFORT.text()

    def key(self, key: str, data: str = "") -> bool:
        step = {"left": -1, "h": -1, "up": -1, "k": -1, "s-tab": -1, "right": 1, "l": 1, "down": 1, "j": 1, "tab": 1,
                "home": -len(EFFORTS), "end": len(EFFORTS)}.get(key)
        if step is not None:
            self.move(step)
        elif key == "escape":
            self.app.pop()
        elif key in ("enter", " "):
            self.app.pop()
            self.on_pick(EFFORTS[self.cursor])
        else:
            return False
        return True
