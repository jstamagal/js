"""The model picker and the effort row of `js --login` (`js.login_tui`).

`ModelPicker` lists every model the saved logins cached, as
`provider/model`, with its context window and price where the model catalog
(`js.model_metadata`) knows them, filtered as you type and by provider;
a model id no login listed can be used as typed. `EffortPicker` is the row
of efforts a role's model runs at, from none of its own to max.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from prompt_toolkit.utils import get_cwidth

from . import messages as msgs, model_metadata, reasoning
from .login_tui_kit import (
    Body,
    Cursor,
    LineEdit,
    Line,
    View,
    cut,
    described,
    fit,
    humanize_tokens,
    matches,
    money,
    page_keys,
    pad,
    rpad,
    search_line,
)

# What the effort row offers: None leaves the effort to the model (or, for
# the default role, to the stock EFFORT).
EFFORTS: tuple[str | None, ...] = (None, "off", *reasoning.EFFORT_LADDER[1:])
EFFORT_MEANINGS: dict[str | None, msgs.Message] = {
    None: msgs.LOGIN_EFFORT_MEANS_INHERIT, "off": msgs.LOGIN_EFFORT_MEANS_OFF,
    "minimal": msgs.LOGIN_EFFORT_MEANS_MINIMAL, "low": msgs.LOGIN_EFFORT_MEANS_LOW,
    "medium": msgs.LOGIN_EFFORT_MEANS_MEDIUM, "high": msgs.LOGIN_EFFORT_MEANS_HIGH,
    "xhigh": msgs.LOGIN_EFFORT_MEANS_XHIGH, "max": msgs.LOGIN_EFFORT_MEANS_MAX,
}


class ModelFacts:
    """What the catalog knows of each `provider/model`, looked up once."""

    def __init__(self) -> None:
        self._found: dict[str, tuple[int | None, int | None, tuple[float, float] | None, bool | None]] = {}

    def of(self, choice: str) -> tuple[int | None, int | None, tuple[float, float] | None, bool | None]:
        """(context window, output limit, (input, output) price per million
        tokens, takes images) of ``choice``; None where unknown."""
        if choice in self._found:
            return self._found[choice]
        provider_id, _slash, model = choice.partition("/")
        context = output = None
        price = None
        images = None
        try:
            limits = (model_metadata.cached_server_limits(model, provider_id)
                      or model_metadata.lookup_limits(model, provider_id))
            if limits is not None:
                context, output = limits.context_window, limits.max_output_tokens
            tiers = model_metadata.model_prices(model, provider_id)
            if tiers:
                price = (float(tiers[0].input or 0), float(tiers[0].output or 0))
            images = model_metadata.accepts_image_input(model, refresh=lambda: None)
        except Exception:  # noqa: BLE001 - the catalog only decorates the list
            pass
        self._found[choice] = (context, output, price, images)
        return self._found[choice]


def model_choices(cache: dict[str, list[str]], saved: Sequence[str] = ()) -> list[str]:
    """Every cached model as `provider/model`: the saved logins' first, each
    provider's models in the order it listed them."""
    order = [pid for pid in sorted(cache) if pid in saved] + [pid for pid in sorted(cache) if pid not in saved]
    return [f"{pid}/{model}" for pid in order for model in cache[pid]]


class ModelPicker(View):
    """Pick a model for a role or a setting. ``on_pick`` gets the model as
    `-m` takes it. ``provider`` keeps the list to one login's models;
    ``roles`` says which roles hold each model, for the description."""

    typing = True

    def __init__(self, app: Any, title: str, on_pick: Callable[[str], None], *, current: str | None = None,
                 provider: str | None = None, typed: bool = True,
                 roles: Callable[[str], list[str]] | None = None) -> None:
        super().__init__(app)
        self._title = title
        self.on_pick = on_pick
        self.typed = typed
        self.roles = roles or (lambda _choice: [])
        self.edit = LineEdit()
        self.all = model_choices(app.cache, list(app.saved))
        self.providers = [None, *dict.fromkeys(choice.partition("/")[0] for choice in self.all)]
        self.provider = provider if provider in self.providers else None
        self.locked = provider is not None
        self.facts: ModelFacts = app.facts
        self.rows: list[str] = []
        self.cursor = 0
        self._refilter()
        if current in self.rows:
            self.cursor = self.rows.index(current)

    def _refilter(self) -> None:
        query = self.edit.text.strip()
        pool = [c for c in self.all if self.provider is None or c.startswith(self.provider + "/")]
        self.rows = [c for c in pool if matches(c, query)] if query else pool
        if query and self.typed and query not in self.rows and " " not in query:
            # A model id no login listed: first when nothing matched it.
            self.rows = [*self.rows, query] if self.rows else [query]
        self.cursor = 0

    def _is_typed(self, choice: str) -> bool:
        return choice not in self.all

    def title(self) -> Line:
        return [("title", self._title)]

    def _pills(self, room: int) -> Line:
        if self.locked:
            return [("quiet", msgs.LOGIN_MODELS_OF.text(provider=self.provider))]
        out: Line = [("quiet", msgs.LOGIN_PICK_PROVIDER_PILLS.text() + " ")]
        for provider in self.providers:
            name = provider or msgs.LOGIN_PICK_ALL.text()
            out.append(("pill", f" {name} ") if provider == self.provider else ("label", f" {name} "))
            out.append(("", " "))
        return fit(out, room)

    def body(self, room: int, height: int) -> Body:
        pool = sum(1 for c in self.all if self.provider is None or c.startswith(self.provider + "/"))
        shown = sum(1 for c in self.rows if not self._is_typed(c))
        head = [search_line(self.edit, room, shown=shown, total=pool, placeholder=msgs.LOGIN_PICK_MODEL_PLACEHOLDER.text()),
                self._pills(room), []]
        ctx_w, price_w = 6, 13
        name_w = max(10, room - ctx_w - price_w - 4)
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        # Only the rows near the cursor ask the catalog.
        near = range(max(0, self.cursor - height), min(len(self.rows), self.cursor + height + 1))
        for index, choice in enumerate(self.rows):
            clicks[index] = lambda _x, index=index: self._click(index)
            if self._is_typed(choice):
                lines.append([("label", "+ "), ("label", cut(msgs.LOGIN_PICK_TYPED.text(model=choice), room - 2))])
                continue
            provider_id, _slash, model = choice.partition("/")
            context, _out, price, _images = self.facts.of(choice) if index in near else (None, None, None, None)
            name = cut(provider_id + "/" + model, name_w)
            head_len = min(len(provider_id) + 1, len(name))
            lines.append([("quiet", name[:head_len]), ("value", name[head_len:]),
                          ("", " " * (name_w - get_cwidth(name))), ("", "  "),
                          ("quiet", rpad(humanize_tokens(context), ctx_w)), ("", "  "),
                          ("money", rpad(f"${money(price[0])}/{money(price[1])}" if price else "", price_w))])
        if not self.rows:
            lines.append([("quiet", msgs.LOGIN_PICK_NO_MODELS.text())])
        foot = self._detail(room) if self.rows else []
        return Body(lines=lines, cursor=self.cursor if self.rows else None, head=head, foot=foot,
                    foot_title=[("value", self.rows[self.cursor])] if self.rows else [], clicks=clicks)

    def _detail(self, room: int) -> list[Line]:
        choice = self.rows[self.cursor]
        if self._is_typed(choice):
            return described(msgs.LOGIN_PICK_TYPED_HELP.text(model=choice), room)
        context, output, price, images = self.facts.of(choice)
        facts: list[str] = []
        if context:
            facts.append(msgs.LOGIN_FACT_CONTEXT.text(tokens=humanize_tokens(context)))
        if output:
            facts.append(msgs.LOGIN_FACT_OUTPUT.text(tokens=humanize_tokens(output)))
        if price:
            facts.append(msgs.LOGIN_FACT_PRICE.text(input=money(price[0]), output=money(price[1])))
        if images:
            facts.append(msgs.LOGIN_FACT_IMAGES.text())
        lines: list[Line] = [[("plain", cut(" · ".join(facts) or msgs.LOGIN_FACT_UNKNOWN.text(), room))]]
        held = self.roles(choice)
        lines.append([("quiet", cut(msgs.LOGIN_FACT_ROLES.text(roles=", ".join(held)) if held
                                    else msgs.LOGIN_FACT_NO_ROLES.text(), room))])
        return lines

    def _click(self, index: int) -> None:
        if index == self.cursor:
            self.key("enter")
        else:
            self.cursor = index

    def hints(self) -> str:
        return (msgs.LOGIN_HINT_MODEL_PICK_LOCKED if self.locked else msgs.LOGIN_HINT_MODEL_PICK).text()

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key)
        if step is not None and key not in ("home", "end"):
            self.cursor = Cursor.step(self.cursor, step, len(self.rows))
            return True
        if key in ("tab", "s-tab") and not self.locked:
            at = self.providers.index(self.provider)
            self.provider = self.providers[(at + (1 if key == "tab" else -1)) % len(self.providers)]
            self._refilter()
            return True
        if key == "escape":
            if self.edit.text:
                self.edit.set("")
                self._refilter()
            else:
                self.app.pop()
            return True
        if key == "enter":
            if self.rows:
                self.app.pop()
                self.on_pick(self.rows[self.cursor])
            return True
        if self.edit.key(key, data):
            self._refilter()
            return True
        return False


class EffortPicker(View):
    """The efforts a model can run at, in a row; Enter hands the one under
    the cursor (None: no effort of its own) to ``on_pick``."""

    def __init__(self, app: Any, title: str, role: str, model: str, current: str | None,
                 on_pick: Callable[[str | None], None], *, inherit: str, inherit_help: str) -> None:
        super().__init__(app)
        self._title = title
        self.role = role
        self.model = model
        self.on_pick = on_pick
        self.inherit = inherit
        self.inherit_help = inherit_help
        self.cursor = EFFORTS.index(current) if current in EFFORTS else 0
        self.custom = current if current not in EFFORTS else None
        self.allowed = reasoning.supported_efforts(model.rpartition("/")[2] or model)

    def title(self) -> Line:
        return [("title", self._title)]

    def _word(self, effort: str | None) -> str:
        return self.inherit if effort is None else effort

    def body(self, room: int, height: int) -> Body:
        lines: list[Line] = [[("label", self.role.upper()), ("quiet", "  →  "), ("value", self.model)], []]
        row: Line = []
        clicks: dict[int, Callable[[int], None]] = {}
        spans: list[tuple[int, int, int]] = []
        used = 0
        rows: list[Line] = []
        for index, effort in enumerate(EFFORTS):
            word = f" {self._word(effort)} "
            cells = get_cwidth(word) + 1
            if used + cells > room and row:
                rows.append(row)
                row, used = [], 0
            off_ladder = (effort not in (None, "off") and self.allowed is not None and effort not in self.allowed)
            style = "pill" if index == self.cursor else ("quiet" if off_ladder else "label")
            spans.append((len(rows), used, index))
            row += [(style, word), ("", " ")]
            used += cells
        rows.append(row)
        start = len(lines)
        for offset, line in enumerate(rows):
            lines.append(line)
            hits = [(x, i) for r, x, i in spans if r == offset]
            clicks[start + offset] = lambda x, hits=hits: self._click(hits, x)
        effort = EFFORTS[self.cursor]
        meaning = self.inherit_help if effort is None else EFFORT_MEANINGS[effort].text()
        extra: list[Line] = []
        if self.custom:
            extra.append([("quiet", msgs.LOGIN_EFFORT_CUSTOM.text(effort=self.custom))])
        if self.allowed is not None and effort not in (None, "off") and effort not in self.allowed:
            nearest = reasoning.snap_effort(effort, self.allowed) or ""
            extra.append([("money", cut(msgs.LOGIN_EFFORT_NEAREST.text(effort=effort, nearest=nearest), room))])
        return Body(lines=lines, foot=described(meaning, room, extra),
                    foot_title=[("value", self._word(effort))], clicks=clicks)

    def _click(self, hits: list[tuple[int, int]], x: int) -> None:
        chosen = None
        for start, index in hits:
            if x >= start:
                chosen = index
        if chosen is None:
            return
        if chosen == self.cursor:
            self.key("enter")
        else:
            self.cursor = chosen

    def hints(self) -> str:
        return msgs.LOGIN_HINT_EFFORT.text()

    def key(self, key: str, data: str = "") -> bool:
        if key in ("left", "h", "up", "k", "s-tab"):
            self.cursor = max(0, self.cursor - 1)
        elif key in ("right", "l", "down", "j", "tab"):
            self.cursor = min(len(EFFORTS) - 1, self.cursor + 1)
        elif key == "home":
            self.cursor = 0
        elif key == "end":
            self.cursor = len(EFFORTS) - 1
        elif key == "escape":
            self.app.pop()
        elif key in ("enter", " "):
            self.app.pop()
            self.on_pick(EFFORTS[self.cursor])
        else:
            return False
        return True


