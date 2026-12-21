"""Setting registry and the default layer for the js harness.

`REGISTRY` (a list of `SettingSpec`) names every runtime setting: its storage
path, type, env-var override, empty-state display and whether it is secret.
What a setting starts with, where it sits and what it does live in ONE file,
`defaults/settings.json`, shipped in the package: each setting in a section
of a tab, its help in the `_NAME` comment above it (`js.settings_file`).
`seed_defaults` and `default_value` read its values, `SettingSpec.tab`,
`.section` and `.doc` the rest; a missing or broken `defaults/settings.json`
stops startup with one line naming the path. The layers over it are
`js.setting_layers`.
"""

from __future__ import annotations

import copy
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import messages as msgs, paths, spelling

# The built-in default layer: every registered setting, laid out in tabs and sections.
PACKAGE_SETTINGS = paths.defaults_dir() / "settings.json"


class DefaultsError(SystemExit):
    """`defaults/settings.json` is missing or does not hold every setting as
    it should. A SystemExit, so an uncaught one ends the process with its
    one-line message."""


# Empty-state display semantics. A setting with no value shows one of these:
EMPTY_OFF = "off"        # boolean setting, explicitly false
EMPTY_NONE = "none"      # no value set (rendered "<none>")
EMPTY_UNSET = "unset"    # param deliberately not sent; provider default wins ("<unset>")


@dataclass(frozen=True)
class SettingSpec:
    """One setting. ``key`` is its name, UPPER_SNAKE (`MODEL`). The key is
    the storage path in the settings dict, split on dots, and the name its
    `set` takes. Its env var is ``JS_<KEY>``
    (`canonical_env_name`)."""

    key: str
    type: str            # "str" | "int" | "float" | "bool" | "json" | "map"
    env: str | None = None      # another env var also read (an older name, or the vendor's own); JS_<KEY> wins over it
    empty: str = EMPTY_NONE     # how an unset value renders
    live: bool = True           # settable live in the REPL
    secret: bool = False        # mask the value in `show`
    aliases: tuple[str, ...] = ()  # jsrc verbs that set ``key``: `model X` is `set MODEL X`

    @property
    def path(self) -> tuple[str, ...]:
        return tuple(self.key.split("."))

    @property
    def default(self) -> Any:
        """This setting's value in `defaults/settings.json`; None when it is `null` there."""
        return default_value(self.key)

    @property
    def tab(self) -> str:
        """The tab of `defaults/settings.json` this setting is in."""
        return _stock().places.get(self.key, ("", ""))[0]

    @property
    def section(self) -> str:
        """The section of its tab this setting is in: what `/set NAME` of a
        section lists it under."""
        return _stock().places.get(self.key, ("", ""))[1]

    @property
    def doc(self) -> str:
        """This setting's help: its `_NAME` comment in `defaults/settings.json`."""
        return _stock().help.get(self.key, "")


# `/help fset NAME` text, one entry per /fset entry that is not a format or a
# palette slot.
FSET_HELP_FILE = paths.defaults_dir() / "help" / "fset.txt"
_help_cache: dict[Path, dict[str, str]] = {}


def read_help(path: Path) -> dict[str, str]:
    """NAME -> help text, read once from the help file at ``path``: a NAME
    alone on a line, then its help indented. `#` lines are comments."""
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


def setting_help() -> dict[str, str]:
    """NAME -> help text: each setting's `_NAME` comment in `defaults/settings.json`."""
    return _stock().help


# Every setting. `/set` lists them in the order of `defaults/settings.json` (`in_layout_order`).
REGISTRY: tuple[SettingSpec, ...] = (
    SettingSpec("REMOVE_TRASH", "bool"),
    SettingSpec("TRASH_BYTES_MAX", "int"),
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
    SettingSpec("TOOL_INSTALLER_USER_AGENT", "str"),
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
    SettingSpec("ARGUMENT_CHARACTERS_MAX", "int"),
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
    SettingSpec("EXA_API_KEY", "str", env="EXA_API_KEY", secret=True),
    SettingSpec("TAVILY_API_KEY", "str", env="TAVILY_API_KEY", secret=True),
    SettingSpec("SERPER_API_KEY", "str", env="SERPER_API_KEY", secret=True),
    SettingSpec("GROK_SEARCH_MODEL", "str"),
    SettingSpec("GROK_SEARCH_TIMEOUT", "int"),
    SettingSpec("SHELL_KILL_UNFINISHED", "bool"),
    SettingSpec("KILL_LOG_FILE", "str", empty=EMPTY_NONE),
    SettingSpec("SHELL_MANAGED_PATH", "bool"),
    SettingSpec("SHELL_ANSWER_EXITS", "map"),
    SettingSpec("SEARCH_ONE_FILE_SYSTEM", "bool"),
    SettingSpec("SEARCH_DEDUPLICATE", "bool"),
    SettingSpec("READ_DEDUPLICATE", "bool"),
    SettingSpec("EDIT_FUZZY", "bool"),
    SettingSpec("EDIT_READ_BYPASS_CHARACTERS", "int"),
    SettingSpec("WRITE_REQUIRE_OVERWRITE", "bool"),
    SettingSpec("HELD_WRITE_MIN", "int"),
    SettingSpec("HELD_TTL", "int"),
    SettingSpec("FILE_REQUIRE_READ", "bool"),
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
    # --- agent ---
    SettingSpec("DEFAULT_AGENT", "str"),
    # --- model ---
    SettingSpec("IMAGE_MODEL", "str"),
    SettingSpec("VIDEO_MODEL", "str"),
    SettingSpec("MUSIC_MODEL", "str"),
    SettingSpec("SFX_MODEL", "str"),
    SettingSpec("TTS_MODEL", "str"),
    SettingSpec("STT_MODEL", "str"),
    SettingSpec("MODEL", "str", aliases=("model",)),
    SettingSpec("MODEL_ROLES", "map", empty=EMPTY_NONE),
    SettingSpec("AUTO_TITLE", "bool"),
    SettingSpec("OUTPUT_TOKENS_MAX", "int",
                env="JS_MAX_OUTPUT_TOKENS", empty=EMPTY_NONE),
    SettingSpec("CONTEXT_SIZE", "int",
                env="JS_CONTEXT_WINDOW", empty=EMPTY_NONE),
    SettingSpec("EFFORT", "str",
                env="JS_REASONING", empty=EMPTY_NONE),
    SettingSpec("THINKING_BUDGET", "int",
                empty=EMPTY_NONE),
    SettingSpec("VISION", "bool", empty=EMPTY_NONE),
    # --- banner ---
    SettingSpec("BANNER", "str"),
    SettingSpec("MOTD_FILE", "str", empty=EMPTY_NONE),
    SettingSpec("MOTD_DIR", "str", empty=EMPTY_NONE),
    # --- display: /fset entries ---
    SettingSpec("REASONING_DISPLAY", "int"),
    SettingSpec("NET_DISPLAY", "int"),
    SettingSpec("TOOLS_DISPLAY", "int"),
    SettingSpec("TOOLS_QUIET", "json"),
    SettingSpec("SHELL_QUIET", "json"),
    SettingSpec("TOOLS_PREVIEW_LINES", "int"),
    SettingSpec("GENERATE_PREVIEW", "str"),
    SettingSpec("GENERATE_PREVIEW_ROWS_MAX", "int"),
    SettingSpec("MARKDOWN", "bool"),
    SettingSpec("RESUME_EXCHANGES", "int"),
    SettingSpec("TRACE", "bool", empty=EMPTY_OFF),
    SettingSpec("KERNEL_VERBOSITY", "str"),
    SettingSpec("KERNEL_LINES_MAX", "int"),
    SettingSpec("EDITING_MODE", "str"),
    SettingSpec("EDITOR_PROGRAM", "str", empty=EMPTY_NONE),
    SettingSpec("EXIT_ARM_TIMEOUT", "float"),
    SettingSpec("PASTE_IMAGE_KEY", "str"),
    SettingSpec("PASTE_COLLAPSE_LINES", "int"),
    SettingSpec("PASTE_COLLAPSE_CHARS", "int"),
    SettingSpec("PASTE_IMAGE_COMMAND", "str",
                empty=EMPTY_NONE),
    SettingSpec("COPY_COMMAND", "str",
                empty=EMPTY_NONE),
    # --- history ---
    SettingSpec("HISTORY_FILE", "str",
                empty=EMPTY_NONE),
    SettingSpec("HISTORY_ORDER", "str"),
    SettingSpec("HISTORY_SIZE", "int"),
    # --- keys ---
    SettingSpec("KEYBINDS_FILE", "str",
                empty=EMPTY_NONE),
    # --- provider ---
    SettingSpec("PROVIDER", "str", empty=EMPTY_NONE, aliases=("provider",)),
    SettingSpec("BASE_URL", "str", empty=EMPTY_NONE, aliases=("baseurl",)),
    SettingSpec("API_KEY", "str", empty=EMPTY_NONE, secret=True, aliases=("apikey",)),
    SettingSpec("EXTRA_HEADERS", "str", empty=EMPTY_NONE, secret=True),
    SettingSpec("PARANOID_MODE", "str"),
    SettingSpec("EXTRA_PARAMS", "map",
                empty=EMPTY_NONE, secret=True),
    # --- limits ---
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
    SettingSpec("READ_BYTES_MAX", "int"),
    SettingSpec("PARALLEL_RESULTS_MAX", "int"),
    SettingSpec("SUBAGENT_DEPTH_MAX", "int"),
    SettingSpec("SUBAGENT_WORKERS_MAX", "int"),
    SettingSpec("SUBAGENT_TREE_MAX", "int"),
    # --- swarm ---
    SettingSpec("SWARM_ACTIVE_MAX", "int"),
    SettingSpec("SWARM_PROCESSES", "int"),
    # --- acp ---
    SettingSpec("ACP_STEER_TIMEOUT", "int"),
    # --- kernel ---
    SettingSpec("SHELL_PROGRAM", "str"),
    SettingSpec("SHELL_WAIT", "int"),
    SettingSpec("PYTHON_KERNEL_WAIT", "int"),
    # --- jail ---
    SettingSpec("JAIL_BIND", "json"),
    SettingSpec("JAIL_HIDE", "json"),
    SettingSpec("JAIL_ENV", "json"),
    SettingSpec("SILENT_OVERFLOW_RECOVERY", "bool"),
    SettingSpec("SIGNED_REASONING_RECOVERY", "bool"),
    # --- runtime ---
    SettingSpec("DEBUG_LOG", "bool", empty=EMPTY_OFF),
    SettingSpec("PARALLEL_TOOLS_MAX", "int"),
    SettingSpec("RETRY_COUNT_MAX", "int"),
    SettingSpec("RETRY_WAIT_MAX", "float"),
    SettingSpec("CONNECT_TIMEOUT", "float"),
    SettingSpec("FIRST_BYTE_TIMEOUT", "float"),
    SettingSpec("STREAM_IDLE_TIMEOUT", "float"),
    SettingSpec("OUTPUT_TOKENS_RETRY_MAX", "int"),
    SettingSpec("OUTPUT_RESUMES_MAX", "int"),
    SettingSpec("STEER_MODE", "str"),
    SettingSpec("REQUEST_LOG", "bool", empty=EMPTY_OFF),
    SettingSpec("REQUEST_LOG_DIR", "str", empty=EMPTY_NONE),
    SettingSpec("TRANSCRIPT_USER_LABEL", "str"),
    SettingSpec("TRANSCRIPT_ASSISTANT_LABEL", "str"),
    SettingSpec("TRANSCRIPT_SPEAKER_FORMAT", "str"),
    SettingSpec("TRANSCRIPT_TIMESTAMP_FORMAT", "str"),
    SettingSpec("TRANSCRIPT_DISABLE_ALL_ON_ERROR", "bool"),
    SettingSpec("TRANSCRIPT_LOG", "bool", empty=EMPTY_OFF),
    SettingSpec("TRANSCRIPT_LOG_DIR", "str", empty=EMPTY_NONE),
    SettingSpec("INLINE_CODE", "bool", empty=EMPTY_OFF),
    SettingSpec("BENCH_FRESH_DIR", "str"),
    # --- events ---
    SettingSpec("EXEC_TIMEOUT", "int"),
    SettingSpec("EXEC_OUTPUT_MAX", "int"),
    # --- compact ---
    SettingSpec("COMPACTION_AUTO", "bool", empty=EMPTY_OFF),
    SettingSpec("COMPACTION_LOG_DIR", "str", empty=EMPTY_NONE),
    SettingSpec("CONTEXT_SIZE_PER_MODEL", "map", empty=EMPTY_NONE),
    SettingSpec("CONTEXT_SIZE_UNKNOWN", "int",
                empty=EMPTY_NONE),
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
    SettingSpec("COMPACTION_HINT_COMMAND", "str",
                empty=EMPTY_NONE),
    # --- subagents ---
    SettingSpec("SUBAGENT_INHERIT_MODEL", "bool",
                empty=EMPTY_OFF),
    SettingSpec("SUBAGENT_MODEL_LOCK", "bool",
                empty=EMPTY_OFF),
    SettingSpec("OBSERVER", "bool", empty=EMPTY_OFF),
    SettingSpec("OBSERVER_MODEL", "str", empty=EMPTY_NONE),
    SettingSpec("OBSERVER_EFFORT", "str", empty=EMPTY_NONE),
    SettingSpec("OBSERVER_AGENTS", "json"),
    # --- tools ---
    SettingSpec("TOOL_ALIASES", "json",
                empty=EMPTY_NONE),
    SettingSpec("TOOL_PROFILES", "json",
                empty=EMPTY_NONE),
    SettingSpec("MODEL_POLICY", "json"),
    SettingSpec("HTTP_USER_AGENT", "str"),
    SettingSpec("JEV_MODEL", "str"),
    SettingSpec("SKILLS_DISABLED", "json"),
    SettingSpec("TERMINAL_COLUMNS", "int"),
    SettingSpec("TERMINAL_ROWS", "int"),
    # --- notebook ---
    SettingSpec("NOTEBOOK_OUTPUT_LINES_MAX", "int"),
    # --- mcp ---
    SettingSpec("MCP_SERVERS", "json",
                empty=EMPTY_NONE, secret=True),
    SettingSpec("MCP_TIMEOUT", "float"),
    # --- sampling ---
    SettingSpec("TEMPERATURE", "float",
                empty=EMPTY_UNSET),
    SettingSpec("TOP_P", "float",
                empty=EMPTY_UNSET),
    SettingSpec("TOP_K", "int",
                empty=EMPTY_UNSET),
    SettingSpec("REPETITION_PENALTY", "float",
                empty=EMPTY_UNSET),
    SettingSpec("PRESENCE_PENALTY", "float",
                empty=EMPTY_UNSET),
    SettingSpec("MIN_P", "float",
                empty=EMPTY_UNSET),
    SettingSpec("TOP_N_SIGMA", "float",
                empty=EMPTY_UNSET),
    SettingSpec("XTC_PROBABILITY", "float",
                empty=EMPTY_UNSET),
    SettingSpec("XTC_THRESHOLD", "float",
                empty=EMPTY_UNSET),
    SettingSpec("DRY_MULTIPLIER", "float",
                empty=EMPTY_UNSET),
    SettingSpec("DRY_BASE", "float",
                empty=EMPTY_UNSET),
    SettingSpec("DRY_ALLOWED_LENGTH", "int",
                empty=EMPTY_UNSET),
    SettingSpec("DRY_PENALTY_LAST_N", "int",
                empty=EMPTY_UNSET),
    SettingSpec("DRY_SEQUENCE_BREAKERS", "json",
                empty=EMPTY_UNSET),
    SettingSpec("TEMPLATE_KWARGS", "str",
                empty=EMPTY_UNSET),
)

SPEC_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in REGISTRY}
# Keyed by `spelling.fold` of the key or alias: any case, any spelling.
SPEC_BY_FOLDED: dict[str, SettingSpec] = {spelling.fold(spec.key): spec for spec in REGISTRY}
SPEC_BY_ALIAS: dict[str, SettingSpec] = {spelling.fold(alias): spec for spec in REGISTRY for alias in spec.aliases}


def alias_spec(verb: str) -> SettingSpec | None:
    """The spec jsrc verb ``verb`` sets (`model X` is `set MODEL X`), in any
    case and spelling (`js.spelling`); None for a verb that is no alias."""
    return SPEC_BY_ALIAS.get(spelling.fold(verb))


def spec_for(name: str) -> SettingSpec | None:
    """The spec a `set` name refers to: its key in any case and spelling
    (`model` is `MODEL`, `UI.TOOLS` is `ui.tools`, COLOUR is COLOR:
    `js.spelling`), or a jsrc verb alias."""
    return SPEC_BY_KEY.get(name) or SPEC_BY_FOLDED.get(spelling.fold(name)) or alias_spec(name)


def canonical_env_name(key: str) -> str:
    """The env var for a setting: ``NAME`` -> ``JS_NAME`` (a dotted display
    setting ``a.b`` -> ``JS_A_B``)."""
    return "JS_" + key.upper().replace(".", "_")


def env_names_for(spec: SettingSpec) -> tuple[str, ...]:
    """Env vars that feed ``spec``, highest precedence first: ``JS_<KEY>``,
    then ``JS_<KEY>`` in its other spellings (`js.spelling`), then
    ``spec.env``, if any."""
    names = spelling.spellings(canonical_env_name(spec.key))
    if spec.env and spec.env not in names:
        return (*names, spec.env)
    return names


# ---------------------------------------------------------------------------
# Dotted-path helpers
# ---------------------------------------------------------------------------

def set_dotted(target: dict, path: tuple[str, ...], value: Any) -> None:
    """Place ``value`` at ``path`` in ``target``, creating dicts as needed."""
    cursor = target
    for part in path[:-1]:
        node = cursor.get(part)
        if not isinstance(node, dict):
            node = {}
            cursor[part] = node
        cursor = node
    cursor[path[-1]] = value


def get_dotted(settings: dict, path: tuple[str, ...], default: Any = None) -> Any:
    """Read ``path`` from ``settings`` with a default when any segment is missing."""
    cursor: Any = settings
    for part in path:
        if not isinstance(cursor, dict) or part not in cursor:
            return default
        cursor = cursor[part]
    return cursor


def parent_spec(key: str) -> SettingSpec | None:
    """The registered setting ``key`` sits under (`EXTRA_PARAMS` for
    `extra_params.organization`, the setting's name in any case and
    spelling), or None."""
    folded = spelling.fold(key)
    for spec in REGISTRY:
        if folded.startswith(spelling.fold(spec.key) + "."):
            return spec
    return None


def child_key(key: str) -> str:
    """``key`` with the setting it sits under spelled as registered and the
    child's own part as typed: `extra_params.Team` is `EXTRA_PARAMS.Team`."""
    spec = parent_spec(key)
    if spec is None:
        return key
    return spec.key + "." + key.split(".", spec.key.count(".") + 1)[-1]


# ---------------------------------------------------------------------------
# The default layer: defaults/settings.json
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Stock:
    """What `defaults/settings.json` holds: the settings, each one's tab and
    section and help, and the tabs and sections in order with their comments."""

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
    """`defaults/settings.json`, read once per path. Raises `DefaultsError`
    naming the file when it is missing, js cannot use it, it is not laid out
    as tabs of sections of settings, or a registered setting is not in it."""
    global _stock_cache
    path = PACKAGE_SETTINGS
    if _stock_cache is not None and _stock_cache.path == path:
        return _stock_cache
    import json

    from . import settings_file  # lazy: settings_file imports this module

    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise _defaults_error(msgs.DEFAULTS_MISSING, path=path) from None
    try:
        layer = settings_file.parse(text, path)
    except settings_file.SettingsFileError as exc:
        raise _defaults_error(msgs.DEFAULTS_BROKEN, error=str(exc)) from None
    document = json.loads(text)
    places: dict[str, tuple[str, str]] = {}
    help_text: dict[str, str] = {}
    order: dict[str, int] = {}
    tabs: dict[str, str] = {}
    sections: dict[tuple[str, str], str] = {}

    def shape_error(where: str) -> BaseException:
        return _defaults_error(msgs.DEFAULTS_BAD_LINE, location=path, error=msgs.DEFAULTS_SHAPE.said(where=where))

    for tab, tab_body in document.items():
        if tab.startswith("_"):
            continue
        if not isinstance(tab_body, dict) or tab != tab.lower():
            raise shape_error(tab)
        tabs[tab] = str(tab_body.get("_comment", ""))
        order.setdefault(tab, len(tabs))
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
    """The settings `defaults/settings.json` holds (`_stock`)."""
    return _stock().settings


def layout_index(key: str) -> int | None:
    """Where setting ``key`` sits in `defaults/settings.json`, counting from
    0; None for no setting."""
    return _stock().order.get(key) if key in _stock().places else None


def tabs() -> list[str]:
    """The tabs of `defaults/settings.json`, in order."""
    return list(_stock().tabs)


def tab_index(name: str) -> int:
    """Where tab ``name`` sits among the tabs; past the last for no tab."""
    names = tabs()
    return names.index(name) if name in names else len(names)


def sections(tab: str) -> list[str]:
    """The sections of ``tab``, in order."""
    return [section for (owner, section) in _stock().sections if owner == tab]


def section_index(tab: str, name: str) -> int:
    """Where section ``name`` sits in ``tab``; past the last for no section."""
    names = sections(tab)
    return names.index(name) if name in names else len(names)


def tab_comment(tab: str) -> str:
    return _stock().tabs.get(tab, "")


def section_comment(tab: str, section: str) -> str:
    return _stock().sections.get((tab, section), "")


def in_layout_order() -> list[SettingSpec]:
    """Every setting, in the order `defaults/settings.json` lays them out."""
    order = _stock().order
    return sorted(REGISTRY, key=lambda spec: order.get(spec.key, len(order)))


def seed_defaults() -> dict:
    """A fresh copy of the settings `defaults/settings.json` holds: the bottom config layer."""
    return copy.deepcopy(package_settings())


def default_value(key: str) -> Any:
    """Registered setting ``key``'s value in `defaults/settings.json`; None when that file leaves
    it unset."""
    spec = spec_for(key)
    path = spec.path if spec is not None else tuple(key.split("."))
    return copy.deepcopy(get_dotted(package_settings(), path))


def knob(settings: dict | None, key: str) -> Any:
    """Setting ``key`` from a settings store, or its `defaults/settings.json` value when the
    store does not hold it."""
    spec = spec_for(key)
    path = spec.path if spec is not None else tuple(key.split("."))
    missing = object()
    value = get_dotted(settings or {}, path, missing)
    return default_value(key) if value is missing else value


def knob_attr(obj: Any, attr: str, key: str) -> Any:
    """``obj.attr`` (a Config or ToolContext field), or setting ``key``'s defaults/settings.json
    value when ``obj`` has no such attribute."""
    value = getattr(obj, attr, None)
    return default_value(key) if value is None else value


# The operator's store: the REPL's live settings, which `/set` changes in
# place (`repl.live_state` binds it). None outside the REPL.
_screen_settings: dict | None = None

# The tab of the settings that only change what is drawn on the operator's
# terminal.
DISPLAY_TAB = "look"


def bind_screen_settings(settings: dict | None) -> None:
    """Bind the operator's store: what every agent draws its display settings from."""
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

# The display settings a turn reads once, as it starts.
TURN_DISPLAY_KEYS = frozenset({"TRACE"})

# How a `/set` reaches the subagents running when it is made (`reach`).
REACH_NOW = "now"            # the next thing each draws
REACH_NEXT_TURN = "turn"     # each one's next turn
REACH_LATER_AGENTS = "later"  # only agents started after it: the running ones keep theirs
REACH_NONE = "none"          # no agent reads it


def reach(key: str) -> str:
    """How a `/set` of ``key`` reaches the subagents running when it is made.
    A display setting is read as it is drawn, or as each turn starts; a
    setting the REPL alone reads reaches none; any other setting a subagent
    took from its parent's turn as it started, and keeps while it runs."""
    spec = spec_for(key) or parent_spec(key)
    if spec is None:
        return REACH_LATER_AGENTS
    if spec.key in TURN_DISPLAY_KEYS:
        return REACH_NEXT_TURN
    if is_display(spec.key):
        return REACH_NOW
    if spec.tab == REPL_TAB:
        return REACH_NONE
    return REACH_LATER_AGENTS


def display_value(settings: dict | None, key: str) -> Any:
    """Setting ``key`` as js draws it now. A display setting is the
    operator's: it is read from the operator's store when one is bound and
    holds it, so a `/set` reaches what every running agent, at any depth,
    draws next. Any other setting, or one that store does not hold, is read
    from ``settings``, the store of the agent drawing; its `defaults/settings.json`
    value when that does not hold it either."""
    if _screen_settings is not None and is_display(key):
        missing = object()
        value = get_dotted(_screen_settings, spec_for(key).path, missing)
        if value is not missing:
            return value
    return knob(settings, key)


_live_settings: ContextVar[dict | None] = ContextVar("js_live_settings", default=None)


# The store bound last in any context: a thread started without a copy of
# the binding context reads it.
_process_settings: dict | None = None
# Startup policy read once per cwd, environment and invocation.
_policy_cache: tuple[tuple, dict] | None = None


def bind_live_settings(settings: dict | None) -> None:
    """Bind the current invocation or turn's live store in this execution context."""
    global _process_settings
    _live_settings.set(settings)
    _process_settings = settings


def _startup_policy() -> dict:
    global _policy_cache
    from . import config

    # os.environ's bytes mapping, compared as one dict.
    environ = os.environ._data  # type: ignore[attr-defined]
    cached = _policy_cache
    if (cached is not None and cached[0][2] is config._invocation
            and cached[0][1] == environ and cached[0][0] == os.getcwd()):
        return cached[1]
    key = (os.getcwd(), dict(environ), config._invocation)
    _policy_cache = (key, config.run_settings(held=True))
    return _policy_cache[1]


def live_value(key: str, settings: dict | None = None) -> Any:
    """Read explicit settings, the bound turn store, or startup policy without migration."""
    store = settings if settings is not None else _live_settings.get()
    if store is None:
        store = _process_settings
    if store is None:
        store = _startup_policy()
    return knob(store, key)


def live_optional_str_setting(live_settings: dict, path: tuple[str, str], default: str | None) -> str | None:
    missing = object()
    raw = get_dotted(live_settings, path, missing)
    if raw is missing:
        return default
    if raw is None or isinstance(raw, str):
        return raw
    return default


def live_bool_setting(live_settings: dict, path: tuple[str, ...], default: bool) -> bool:
    raw = get_dotted(live_settings, path, default)
    return raw if isinstance(raw, bool) else default
