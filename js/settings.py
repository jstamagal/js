"""Values, tabs, sections and help come from defaults/settings.json; REGISTRY holds names and
types."""

from __future__ import annotations

import contextlib
import copy
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import messages as msgs, paths, spelling

PACKAGE_SETTINGS = paths.defaults_dir() / "settings.json"


class DefaultsError(SystemExit):
    """`defaults/settings.json` is missing or does not hold every setting as
    it should. A SystemExit, so an uncaught one ends the process with its
    one-line message."""


EMPTY_OFF = "off"
EMPTY_NONE = "none"      # no value set (rendered "<none>")
EMPTY_UNSET = "unset"    # param deliberately not sent; provider default wins ("<unset>")


@dataclass(frozen=True)
class SettingSpec:
    key: str
    type: str
    env: str | None = None      # another env var also read (an older name, or the vendor's own); JS_<KEY> wins over it
    empty: str = EMPTY_NONE
    secret: bool = False
    aliases: tuple[str, ...] = ()  # jsrc verbs that set ``key``: `model X` is `set MODEL X`

    @property
    def default(self) -> Any:
        return default_value(self.key)

    @property
    def tab(self) -> str:
        return _stock().places.get(self.key, ("", ""))[0]

    @property
    def section(self) -> str:
        return _stock().places.get(self.key, ("", ""))[1]

    @property
    def doc(self) -> str:
        return _stock().help.get(self.key, "")


# `/help fset NAME` text, one entry per /fset entry that is not a format or a
# palette slot.
FSET_HELP_FILE = paths.stock_etc_dir() / "help" / "fset.txt"
_help_cache: dict[Path, dict[str, str]] = {}


def read_help(path: Path) -> dict[str, str]:
    if path == FSET_HELP_FILE:
        path = paths.find(Path("help") / path.name) or path
    if path not in _help_cache:
        entries: dict[str, list[str]] = {}
        current: list[str] | None = None
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                continue
            if line and not line[0].isspace():
                current = entries.setdefault(line.strip(), [])
            elif current is not None:
                current.append(line.strip())
        _help_cache[path] = {name: " ".join(" ".join(body).split()) for name, body in entries.items()}
    return _help_cache[path]


# Every setting. `/set` lists them in the order of `defaults/settings.json` (`in_layout_order`).
REGISTRY: tuple[SettingSpec, ...] = (
    SettingSpec("TOOL_ARGUMENT_STRICT", "bool"),
    SettingSpec("JAIL_CLEAN_PRIVATE_DIRS", "bool"),
    SettingSpec("JAIL_HIDE_NETWORK_FILESYSTEMS", "bool"),
    SettingSpec("JAIL_HIDE_OPERATOR_HOME", "bool"),
    SettingSpec("JAIL_BASE_HIDDEN_DIRS", "json"),
    SettingSpec("JAIL_ROOT", "str"),
    SettingSpec("JAIL_SYSTEM_DIRS", "json"),
    SettingSpec("HOOK_SHELL_PROGRAM", "str"),
    SettingSpec("SWARM_SPAWN_MAX", "int"),
    SettingSpec("SESSION_TEXT_AUTO_REFRESH", "bool"),
    SettingSpec("ROTATE_AGE", "str"),
    SettingSpec("ROTATE_AGE_MIN", "str"),
    SettingSpec("ROTATE_FORMAT", "str"),
    SettingSpec("SESSION_STATUS_MARK", "str"),
    SettingSpec("SESSION_QUICK_REPLY_CHARACTERS_MAX", "int"),
    SettingSpec("SESSION_QUICK_TOOL_CALLS_MAX", "int"),
    SettingSpec("SESSION_QUICK_TURNS_MAX", "int"),
    SettingSpec("SESSION_SCRIPT_MODES", "json"),
    SettingSpec("SESSION_HIDDEN_KINDS", "json"),
    SettingSpec("SESSION_SORT", "str"),
    SettingSpec("DOWNLOAD_RETRY_WAIT", "int"),
    SettingSpec("DOWNLOAD_RETRIES_MAX", "int"),
    SettingSpec("DOWNLOAD_CONNECTIONS_MAX", "int"),
    SettingSpec("DOWNLOAD_SPLITS_MAX", "int"),
    SettingSpec("TOOL_BINARY_PATH_FALLBACK", "bool"),
    SettingSpec("TMP_AGE_MAX", "float"),
    SettingSpec("CLEANUP_DIRS", "json"),
    SettingSpec("CLEANUP_ARCHIVE_AGE_MAX", "float"),
    SettingSpec("CLEANUP_GZIP_AGE_MAX", "float"),
    SettingSpec("CLEANUP_TAR_AGE_MAX", "float"),
    SettingSpec("BUMP_DEPS_THREADS_FILE", "str"),
    SettingSpec("DOTENV_WALK_UP", "bool"),
    SettingSpec("ENDPOINT_DEFAULT_KEY", "str", secret=True),
    SettingSpec("MODEL_CONTEXT_PROBE", "bool"),
    SettingSpec("MODEL_CATALOG_AGE_MAX", "float"),
    SettingSpec("MODEL_CATALOG_AUTO_REFRESH", "bool"),
    SettingSpec("LOCAL_API_KEY_PLACEHOLDER", "str"),
    SettingSpec("PROJECT_INSTRUCTION_FILES", "json"),
    SettingSpec("GLOBAL_INSTRUCTION_FILES", "json"),
    SettingSpec("PASTE_IMAGE_TIMEOUT", "float"),
    SettingSpec("PASTE_IMAGE_BACKENDS", "json"),
    SettingSpec("NOTE_TIMESTAMP_FORMAT", "str"),
    SettingSpec("SPELLCHECK_TIMEOUT", "float"),
    SettingSpec("SPELLCHECK_LANGUAGE", "str"),
    SettingSpec("SPINNER_FRAMES", "str"),
    SettingSpec("SCROLLBACK_LINES_MAX", "int"),
    SettingSpec("SCREEN_REDRAWS_MAX", "int"),
    SettingSpec("WINDOW_MAX", "int"),
    SettingSpec("WINDOW_CLOSE", "str"),
    SettingSpec("BOARD_LINES_MAX", "int"),
    SettingSpec("MARKDOWN_HARD_BREAKS", "bool"),
    SettingSpec("MARKDOWN_INLINE_PADDING", "str"),
    SettingSpec("EXCHANGE_ARGUMENT_STYLE", "str"),
    SettingSpec("EXCHANGE_HEADER_STYLE", "str"),
    SettingSpec("MARKDOWN_HEADING_FOUR_STYLE", "str"),
    SettingSpec("MARKDOWN_HEADING_THREE_STYLE", "str"),
    SettingSpec("MARKDOWN_HEADING_TWO_STYLE", "str"),
    SettingSpec("SHELL_LIVE_LINES_MAX", "int"),
    SettingSpec("DIFF_HUNK_GAP", "str"),
    SettingSpec("DISPLAY_ELLIPSIS", "str"),
    SettingSpec("ARGUMENT_NEWLINE_MARK", "str"),
    SettingSpec("TABLE_RULE", "str"),
    SettingSpec("EXCHANGE_RAIL", "str"),
    SettingSpec("EXCHANGE_MARK_FAILED", "str"),
    SettingSpec("EXCHANGE_MARK_OK", "str"),
    SettingSpec("EXCHANGE_MARK_NO", "str"),
    SettingSpec("EXCHANGE_MARK_RUNNING", "str"),
    SettingSpec("LOOP_BACKOFF_MAX", "int"),
    SettingSpec("LOOP_FAILURES_MAX", "int"),
    SettingSpec("LOOP_ATTEMPTS_MULTIPLIER", "int"),
    SettingSpec("TOOLBOX_REQUIRE_BOUND_NAMES", "bool"),
    SettingSpec("TOOLBOX_SEED_EXAMPLES", "bool"),
    SettingSpec("TYPESAFE_API_KEY", "str", env="TYPESAFE_API_KEY", secret=True),
    SettingSpec("SUBAGENT_RESULT_SHARE", "bool"),
    SettingSpec("SUBAGENT_WAKE", "bool"),
    SettingSpec("SUBAGENT_BOARD_LIVE", "bool"),
    SettingSpec("HERDR_REPORT", "bool"),
    SettingSpec("BROWSER_FALLBACK_FILE", "str"),
    SettingSpec("TERMINAL_ENVIRONMENT_INHERIT", "bool"),
    SettingSpec("TERMINAL_SHELL_PROGRAM", "str"),
    SettingSpec("BROWSE_ALLOW_PRIVATE_NETWORK", "bool"),
    SettingSpec("BROWSE_STEALTH", "bool"),
    SettingSpec("CONTEXT7_API_KEY", "str", env="CONTEXT7_API_KEY", secret=True),
    SettingSpec("SERPER_API_KEY", "str", env="SERPER_API_KEY", secret=True),
    SettingSpec("GROK_SEARCH_MODEL", "str"),
    SettingSpec("GROK_SEARCH_TIMEOUT", "int"),
    SettingSpec("SHELL_KILL_UNFINISHED", "bool"),
    SettingSpec("KILL_LOG_FILE", "str"),
    SettingSpec("SHELL_MANAGED_PATH", "bool"),
    SettingSpec("SHELL_ANSWER_EXITS", "map"),
    SettingSpec("SEARCH_ONE_FILE_SYSTEM", "bool"),
    SettingSpec("SEARCH_DEDUPLICATE", "bool"),
    SettingSpec("EDIT_FUZZY", "bool"),
    SettingSpec("EDIT_READ_BYPASS_CHARACTERS", "int"),
    SettingSpec("TOOL_ERRORS_MAX", "int"),
    SettingSpec("ANTHROPIC_REQUIRED_EFFORT", "str"),
    SettingSpec("ANTHROPIC_THINKING_DISPLAY", "str"),
    SettingSpec("ANTHROPIC_PROMPT_CACHE", "bool"),
    SettingSpec("CLAUDE_PROXY_INCLUDE_REASONING", "bool"),
    SettingSpec("DEEPSEEK_REASONING_TOKENS_MAX", "int"),
    SettingSpec("ANTHROPIC_OUTPUT_TOKENS_MAX", "int"),
    SettingSpec("COMPACTION_CONSECUTIVE_MAX", "int"),
    SettingSpec("COMPACTION_SUMMARY_REQUEST_TOKENS_MAX", "int"),
    SettingSpec("COMPACTION_HINT_TIMEOUT", "int"),
    SettingSpec("COMPACTION_HINT_SHELL_PROGRAM", "str"),
    SettingSpec("COMPACTION_OVERFLOW_KEEP_TOOL_RESULTS", "int"),
    SettingSpec("COMPACTION_OVERFLOW_ROUNDS_MAX", "int"),
    SettingSpec("RETRY_BACKOFF_JITTER", "float"),
    SettingSpec("RETRY_BACKOFF_MAX", "float"),
    SettingSpec("RETRY_BACKOFF_MULTIPLIER", "float"),
    SettingSpec("RETRY_BACKOFF_START", "float"),
    SettingSpec("DEFAULT_AGENT", "str"),
    SettingSpec("IMAGE_MODEL", "str"),
    SettingSpec("VIDEO_MODEL", "str"),
    SettingSpec("MUSIC_MODEL", "str"),
    SettingSpec("SFX_MODEL", "str"),
    SettingSpec("TTS_MODEL", "str"),
    SettingSpec("STT_MODEL", "str"),
    SettingSpec("MODEL", "str", aliases=("model",)),
    SettingSpec("MODEL_ROLES", "map"),
    SettingSpec("AUTO_TITLE", "bool"),
    SettingSpec("AUTO_TITLE_CHECK", "int"),
    SettingSpec("OUTPUT_TOKENS_MAX", "int", env="JS_MAX_OUTPUT_TOKENS"),
    SettingSpec("CONTEXT_SIZE", "int", env="JS_CONTEXT_WINDOW"),
    SettingSpec("EFFORT", "str", env="JS_REASONING"),
    SettingSpec("THINKING_BUDGET", "int"),
    SettingSpec("VISION", "bool"),
    SettingSpec("BANNER", "str"),
    SettingSpec("MOTD_FILE", "str"),
    SettingSpec("MOTD_DIR", "str"),
    SettingSpec("DEBUG", "bool"),
    SettingSpec("GENERATE_PREVIEW", "str"),
    SettingSpec("GENERATE_PREVIEW_ROWS_MAX", "int"),
    SettingSpec("MARKDOWN", "bool"),
    SettingSpec("RESUME_EXCHANGES", "int"),
    SettingSpec("EDITING_MODE", "str"),
    SettingSpec("EDITOR_PROGRAM", "str"),
    SettingSpec("EXIT_ARM_TIMEOUT", "float"),
    SettingSpec("PASTE_IMAGE_KEY", "str"),
    SettingSpec("PASTE_COLLAPSE_LINES", "int"),
    SettingSpec("PASTE_COLLAPSE_CHARS", "int"),
    SettingSpec("PASTE_IMAGE_COMMAND", "str"),
    SettingSpec("COPY_COMMAND", "str"),
    SettingSpec("HISTORY_FILE", "str"),
    SettingSpec("HISTORY_ORDER", "str"),
    SettingSpec("HISTORY_SIZE", "int"),
    SettingSpec("KEYBINDS_FILE", "str"),
    SettingSpec("PROVIDER", "str", aliases=("provider",)),
    SettingSpec("BASE_URL", "str", aliases=("baseurl",)),
    SettingSpec("API_KEY", "str", secret=True, aliases=("apikey",)),
    SettingSpec("EXTRA_HEADERS", "str", secret=True),
    SettingSpec("PARANOID_MODE", "str"),
    SettingSpec("EXTRA_PARAMS", "map", secret=True),
    SettingSpec("SHELL_OUTPUT_MAX", "int"),
    SettingSpec("TOOL_RESULT_INLINE_MAX", "int"),
    SettingSpec("TOOL_RESULT_MAX", "int"),
    SettingSpec("TOOL_MEDIA_MAX", "int"),
    SettingSpec("FETCH_TIMEOUT", "int"),
    SettingSpec("SHELL_ENV_KEEP", "json"),
    SettingSpec("BROWSE_TIMEOUT", "int"),
    SettingSpec("DOWNLOAD_TIMEOUT", "int"),
    SettingSpec("DOWNLOAD_MAX", "int"),
    SettingSpec("INLINE_CODE_TIMEOUT", "int"),
    SettingSpec("READ_LINES_MAX", "int"),
    SettingSpec("FILE_BYTES_MAX", "int"),
    SettingSpec("PARALLEL_RESULTS_MAX", "int"),
    SettingSpec("SUBAGENT_DEPTH_MAX", "int"),
    SettingSpec("SUBAGENT_WORKERS_MAX", "int"),
    SettingSpec("SUBAGENT_TREE_MAX", "int"),
    SettingSpec("SWARM_ACTIVE_MAX", "int"),
    SettingSpec("SWARM_PROCESSES", "int"),
    SettingSpec("ACP_STEER_TIMEOUT", "int"),
    # --- web ---
    SettingSpec("WEB_PORT", "int"),
    SettingSpec("SHELL_PROGRAM", "str"),
    SettingSpec("SHELL_WAIT", "int"),
    SettingSpec("PYTHON_KERNEL_WAIT", "int"),
    SettingSpec("JAIL_BIND", "json"),
    SettingSpec("JAIL_HIDE", "json"),
    SettingSpec("JAIL_ENV", "json"),
    SettingSpec("SILENT_OVERFLOW_RECOVERY", "bool"),
    SettingSpec("SIGNED_REASONING_RECOVERY", "bool"),
    SettingSpec("PARALLEL_TOOLS_MAX", "int"),
    SettingSpec("RETRY_COUNT_MAX", "int"),
    SettingSpec("RETRY_WAIT_MAX", "float"),
    SettingSpec("CONNECT_TIMEOUT", "float"),
    SettingSpec("FIRST_BYTE_TIMEOUT", "float"),
    SettingSpec("STREAM_IDLE_TIMEOUT", "float"),
    SettingSpec("OUTPUT_TOKENS_RETRY_MAX", "int"),
    SettingSpec("OUTPUT_RESUMES_MAX", "int"),
    SettingSpec("STEER_MODE", "str"),
    SettingSpec("INLINE_CODE", "bool", empty=EMPTY_OFF),
    SettingSpec("BENCH_FRESH_DIR", "str"),
    SettingSpec("EXEC_TIMEOUT", "int"),
    SettingSpec("EXEC_OUTPUT_MAX", "int"),
    SettingSpec("COMPACTION_AUTO", "bool", empty=EMPTY_OFF),
    SettingSpec("CONTEXT_SIZE_PER_MODEL", "map"),
    SettingSpec("CONTEXT_SIZE_UNKNOWN", "int"),
    SettingSpec("COMPACTION_WARN_AT", "float"),
    SettingSpec("COMPACTION_START_AT", "float"),
    SettingSpec("COMPACTION_FORCE_AT", "float"),
    SettingSpec("COMPACTION_HEADROOM_TOKENS", "int"),
    SettingSpec("COMPACTION_REPLY_RESERVE_TOKENS", "int"),
    SettingSpec("COMPACTION_KEEP_RECENT_TOKENS", "int"),
    SettingSpec("COMPACTION_KEEP_RECENT_SHARE", "float"),
    SettingSpec("COMPACTION_MIN_SAVINGS_TOKENS", "int"),
    SettingSpec("COMPACTION_KEEP_TOOL_RESULTS", "int"),
    SettingSpec("COMPACTION_REATTACH_FILES_MAX", "int"),
    SettingSpec("COMPACTION_REATTACH_TOKENS_MAX", "int"),
    SettingSpec("COMPACTION_REATTACH_FILE_TOKENS_MAX", "int"),
    SettingSpec("COMPACTION_CHARS_PER_TOKEN", "float"),
    SettingSpec("ATTACHMENT_INLINE_MAX", "int"),
    SettingSpec("COMPACTION_EXTERNAL_MODEL", "str"),
    SettingSpec("COMPACTION_SUMMARY_TOKENS_MAX", "int"),
    SettingSpec("COMPACTION_SUMMARY_RESULT_CHARS_MAX", "int"),
    SettingSpec("COMPACTION_REUSE_CACHE", "bool"),
    SettingSpec("COMPACTION_FAILURES_MAX", "int"),
    SettingSpec("COMPACTION_CACHE_TTL", "int"),
    SettingSpec("CACHE_KEEPALIVE", "bool"),
    SettingSpec("CACHE_KEEPALIVE_IDLE_MAX", "int"),
    SettingSpec("CACHE_KEEPALIVE_COMPACTION", "bool"),
    SettingSpec("CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN", "int"),
    SettingSpec("COMPACTION_HINT_COMMAND", "str"),
    SettingSpec("SUBAGENT_INHERIT_MODEL", "bool", empty=EMPTY_OFF),
    SettingSpec("SUBAGENT_MODEL_LOCK", "bool", empty=EMPTY_OFF),
    SettingSpec("OBSERVER", "bool", empty=EMPTY_OFF),
    SettingSpec("OBSERVER_MODEL", "str"),
    SettingSpec("OBSERVER_EFFORT", "str"),
    SettingSpec("OBSERVER_AGENTS", "json"),
    SettingSpec("TOOL_ALIASES", "json"),
    SettingSpec("TOOL_PROFILES", "json"),
    SettingSpec("MODEL_POLICY", "json"),
    SettingSpec("HTTP_USER_AGENT", "str"),
    SettingSpec("JEV_MODEL", "str"),
    SettingSpec("SKILLS_DISABLED", "json"),
    SettingSpec("TERMINAL_COLUMNS", "int"),
    SettingSpec("TERMINAL_ROWS", "int"),
    SettingSpec("NOTEBOOK_OUTPUT_LINES_MAX", "int"),
    SettingSpec("MCP_SERVERS", "json", secret=True),
    SettingSpec("MCP_TIMEOUT", "float"),
    SettingSpec("TEMPERATURE", "float", empty=EMPTY_UNSET),
    SettingSpec("TOP_P", "float", empty=EMPTY_UNSET),
    SettingSpec("TOP_K", "int", empty=EMPTY_UNSET),
    SettingSpec("REPETITION_PENALTY", "float", empty=EMPTY_UNSET),
    SettingSpec("PRESENCE_PENALTY", "float", empty=EMPTY_UNSET),
    SettingSpec("MIN_P", "float", empty=EMPTY_UNSET),
    SettingSpec("TOP_N_SIGMA", "float", empty=EMPTY_UNSET),
    SettingSpec("XTC_PROBABILITY", "float", empty=EMPTY_UNSET),
    SettingSpec("XTC_THRESHOLD", "float", empty=EMPTY_UNSET),
    SettingSpec("DRY_MULTIPLIER", "float", empty=EMPTY_UNSET),
    SettingSpec("DRY_BASE", "float", empty=EMPTY_UNSET),
    SettingSpec("DRY_ALLOWED_LENGTH", "int", empty=EMPTY_UNSET),
    SettingSpec("DRY_PENALTY_LAST_N", "int", empty=EMPTY_UNSET),
    SettingSpec("DRY_SEQUENCE_BREAKERS", "json", empty=EMPTY_UNSET),
    SettingSpec("TEMPLATE_KWARGS", "str", empty=EMPTY_UNSET),
)

SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in REGISTRY}
SPEC_BY_FOLDED: dict[str, SettingSpec] = {spelling.fold(spec.key): spec for spec in REGISTRY}
SPEC_BY_ALIAS: dict[str, SettingSpec] = {spelling.fold(alias): spec for spec in REGISTRY for alias in spec.aliases}


def alias_spec(verb: str) -> SettingSpec | None:
    return SPEC_BY_ALIAS.get(spelling.fold(verb))


def spec_for(name: str) -> SettingSpec | None:
    return SPEC_BY_KEY.get(name) or SPEC_BY_FOLDED.get(spelling.fold(name)) or alias_spec(name)


def env_names_for(spec: SettingSpec) -> tuple[str, ...]:
    names = spelling.spellings("JS_" + spec.key)
    if spec.env and spec.env not in names:
        return (*names, spec.env)
    return names


def set_dotted(target: dict, path: tuple[str, ...], value: Any) -> None:
    cursor = target
    for part in path[:-1]:
        node = cursor.get(part)
        if not isinstance(node, dict):
            node = {}
            cursor[part] = node
        cursor = node
    cursor[path[-1]] = value


def get_dotted(settings: dict, path: tuple[str, ...], default: Any = None) -> Any:
    cursor: Any = settings
    for part in path:
        if not isinstance(cursor, dict) or part not in cursor:
            return default
        cursor = cursor[part]
    return cursor


def parent_spec(key: str) -> SettingSpec | None:
    head, dot, _rest = key.partition(".")
    return SPEC_BY_FOLDED.get(spelling.fold(head)) if dot else None


@dataclass(frozen=True)
class _Stock:
    path: Path
    settings: dict
    places: dict[str, tuple[str, str]]
    help: dict[str, str]
    order: dict[str, int]
    tabs: dict[str, str]
    sections: dict[tuple[str, str], str]


_stock_cache: _Stock | None = None


def _defaults_error(message: msgs.Message, **fields) -> BaseException:
    return DefaultsError(msgs.line_for(message, file=sys.stderr, **fields))


def _stock() -> _Stock:
    global _stock_cache
    path = PACKAGE_SETTINGS
    if _stock_cache is not None and _stock_cache.path is path:
        return _stock_cache
    from . import settings_file  # lazy: settings_file imports this module

    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise _defaults_error(msgs.DEFAULTS_MISSING, path=path) from None
    try:
        layer = settings_file.parse(text, path)
    except settings_file.SettingsFileError as exc:
        raise _defaults_error(msgs.DEFAULTS_BROKEN, error=str(exc)) from None
    if layer.unknown:
        raise _defaults_error(msgs.DEFAULTS_BROKEN, error=layer.unknown[0])
    places: dict[str, tuple[str, str]] = {}
    help_text: dict[str, str] = {}
    order: dict[str, int] = {}
    tabs: dict[str, str] = {}
    sections: dict[tuple[str, str], str] = {}

    def shape_error(where: str) -> BaseException:
        return _defaults_error(msgs.DEFAULTS_BAD_LINE, location=path, error=msgs.DEFAULTS_SHAPE.said(where=where))

    for tab, tab_body in layer.document.items():
        if tab.startswith("_"):
            continue
        if not isinstance(tab_body, dict) or tab != tab.lower():
            raise shape_error(tab)
        tabs[tab] = str(tab_body.get("_comment", ""))
        for section, body in tab_body.items():
            if section.startswith("_"):
                continue
            if not isinstance(body, dict) or section != section.lower():
                raise shape_error(f"{tab}.{section}")
            sections[(tab, section)] = str(body.get("_comment", ""))
            for key, value in body.items():
                if key.startswith("_"):
                    continue
                if isinstance(value, dict) and key == key.lower():
                    raise shape_error(f"{tab}.{section}.{key}")
                places[key] = (tab, section)
                order[key] = len(order)
                help_text[key] = str(body.get("_" + key, ""))
    unlisted = [spec.key for spec in REGISTRY if spec.key not in places]
    if unlisted or layer.fset:
        raise _defaults_error(msgs.DEFAULTS_UNLISTED, path=path, keys=", ".join(unlisted or layer.fset))
    values = {key: value for key, value in layer.settings.items() if value is not None}
    _stock_cache = _Stock(path, values, places, help_text, order, tabs, sections)
    return _stock_cache


def package_settings() -> dict:
    return _stock().settings


def layout_index(key: str) -> int | None:
    return _stock().order.get(key)


def tabs() -> list[str]:
    return list(_stock().tabs)


def sections(tab: str) -> list[str]:
    return [section for (owner, section) in _stock().sections if owner == tab]


def tab_comment(tab: str) -> str:
    return _stock().tabs.get(tab, "")


def section_comment(tab: str, section: str) -> str:
    return _stock().sections.get((tab, section), "")


def in_layout_order() -> list[SettingSpec]:
    order = _stock().order
    return sorted(REGISTRY, key=lambda spec: order.get(spec.key, len(order)))


def seed_defaults() -> dict:
    return copy.deepcopy(package_settings())


def default_value(key: str) -> Any:
    return copy.deepcopy(package_settings().get(key))


def knob(settings: dict | None, key: str) -> Any:
    return settings[key] if settings and key in settings else default_value(key)


def knob_attr(obj: Any, attr: str, key: str) -> Any:
    """Falls back to the default value when the attribute is missing or None."""
    value = getattr(obj, attr, None)
    return default_value(key) if value is None else value


# The operator's store: the REPL's live settings, which `/set` changes in
# place (`repl.live_state` binds it). None outside the REPL.
_screen_settings: dict | None = None

DISPLAY_TAB = "look"


def bind_screen_settings(settings: dict | None) -> None:
    global _screen_settings
    _screen_settings = settings


def is_display(key: str) -> bool:
    """Whether setting ``key`` only changes what is drawn on the operator's
    terminal: a setting of `DISPLAY_TAB`."""
    spec = spec_for(key)
    return spec is not None and spec.tab == DISPLAY_TAB


# The tab of the settings the REPL alone reads: its start, its input line
# and its prompt history.
REPL_TAB = "repl"

REACH_NOW = "now"            # the next thing each draws
REACH_LATER_AGENTS = "later"  # only agents started after it: the running ones keep theirs
REACH_NONE = "none"          # no agent reads it


def reach(key: str) -> str:
    """Most settings reach agents started later; running subagents keep what they took at start."""
    spec = spec_for(key) or parent_spec(key)
    if spec is None:
        return REACH_LATER_AGENTS
    if is_display(spec.key):
        return REACH_NOW
    if spec.tab == REPL_TAB:
        return REACH_NONE
    return REACH_LATER_AGENTS


def display_value(settings: dict | None, key: str) -> Any:
    """Display settings come from the operator's store when it holds them; others from the
    agent's."""
    if key in _samples.get():
        return _samples.get()[key]
    return knob(_screen_settings if _screen_settings and key in _screen_settings and is_display(key) else settings, key)


_samples: ContextVar[dict] = ContextVar("js_samples", default={})


@contextlib.contextmanager
def sampling(**values: Any):
    token = _samples.set({**_samples.get(), **values})
    try:
        yield
    finally:
        _samples.reset(token)


_live_settings: ContextVar[dict | None] = ContextVar("js_live_settings", default=None)


# The store bound last in any context: a thread started without a copy of
# the binding context reads it.
_process_settings: dict | None = None
_policy_cache: tuple[tuple, dict] | None = None


def bind_live_settings(settings: dict | None) -> None:
    global _process_settings
    _live_settings.set(settings)
    _process_settings = settings


def use_stock_values() -> None:
    """live_value then reads defaults alone, skipping the startup policy."""
    _live_settings.set({})


def _startup_policy() -> dict:
    global _policy_cache
    from . import config

    # Private _data: comparing it took 0.4 us, os.environ 20 us, with 69 variables.
    environ = os.environ._data  # type: ignore[attr-defined]
    cached = _policy_cache
    if (cached is not None and cached[0][2] is config._invocation
            and cached[0][1] == environ and cached[0][0] == os.getcwd()):
        return cached[1]
    key = (os.getcwd(), dict(environ), config._invocation)
    # Checking a PROVIDER can read settings again; this binding stops that recursion and a catalog
    # refresh.
    bound = _live_settings.set({"MODEL_CATALOG_AUTO_REFRESH": False})
    try:
        _policy_cache = (key, config.run_settings(held=True))
    finally:
        _live_settings.reset(bound)
    return _policy_cache[1]


def live_value(key: str, settings: dict | None = None) -> Any:
    store = settings if settings is not None else _live_settings.get()
    if store is None:
        store = _process_settings
    if store is None:
        store = _startup_policy()
    return knob(store, key)
