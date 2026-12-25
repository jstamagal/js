"""Turn-stat aggregation + JSON/CSV emit for js --bench and --stats-json/--stats-csv.

A "turn" is one user prompt run to completion; it makes one or more model calls
(extra calls when the model uses tools). run_turn fills a per-call list of dicts
(see its `call_stats` param); `summarize_calls` folds those into one row.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import messages as msgs, settings_file

# CSV column order; JSON rows carry the same keys (plus any caller extras).
ROW_FIELDS = (
    "name",
    "prompt",
    "max_tokens",
    "ok",
    "calls",
    "ttft_s",
    "wall_s",
    "stream_s",
    "output_tokens",
    "prompt_tokens",
    "cached_tokens",
    "tok_per_s",
    "finish_reason",
    "error",
)

# A js --bench row's CSV columns: the agent it ran and whether it continued a
# benchmark an earlier run of the same run left unfinished.
BENCH_ROW_FIELDS = (*ROW_FIELDS, "agent", "resumed")


def _round(value: float | None) -> float | None:
    return round(value, 4) if isinstance(value, (int, float)) else None


def rate(written: Iterable[tuple[float, float] | None]) -> float | None:
    """Tokens a second while the model wrote, over the replies whose
    `ModelStreamResult.written` these are; None when none of them says."""
    known = [reply for reply in written if reply is not None]
    return sum(tokens for tokens, _ in known) / sum(seconds for _, seconds in known) if known else None


def summarize_calls(call_stats: list[dict], *, wall_s: float | None = None) -> dict[str, Any]:
    """Fold a turn's per-call records into one summary row. The token counts
    are None when no call's provider said them.

    ttft is the first call's that produced a token. All token
    counts are cumulative across the turn's calls — prompt_tokens, cached_tokens,
    and output_tokens share one denominator so their ratios stay meaningful.
    stream_s sums stream time; tok_per_s is `rate` over the turn's calls.
    """
    stream_s = sum((c.get("stream_s") or 0.0) for c in call_stats)
    tokens = {name: sum(int(c.get(name) or 0) for c in call_stats)
              for name in ("output_tokens", "prompt_tokens", "cached_tokens")}
    if call_stats and not any(tokens.values()):
        tokens = dict.fromkeys(tokens)
    ttft = next((c.get("ttft_s") for c in call_stats if c.get("ttft_s") is not None), None)
    return {
        "calls": len(call_stats),
        "ttft_s": _round(ttft),
        "wall_s": _round(wall_s),
        "stream_s": _round(stream_s),
        **tokens,
        "tok_per_s": _round(rate(c.get("written") for c in call_stats)),
        "finish_reason": call_stats[-1].get("finish_reason") if call_stats else None,
    }


def write_json(path: str | Path, payload: dict) -> None:
    settings_file.write_text(path, json.dumps(payload, indent=2, default=str) + "\n", mode=None)


def write_csv(path: str | Path, rows: list[dict], fields: tuple[str, ...] = ROW_FIELDS) -> None:
    text = io.StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=list(fields), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    settings_file.write_text(path, text.getvalue(), mode=None)


def write_requested(json_path, csv_path, payload, rows, *, announce: bool = False,
                    fields: tuple[str, ...] = ROW_FIELDS) -> bool:
    """``payload`` written to ``json_path`` and ``rows`` to ``csv_path`` in
    the columns ``fields``, each when it is set; a file that cannot be written
    is reported on stderr. False when one was not written."""
    ok = True
    for path, writer, data in ((json_path, write_json, payload),
                               (csv_path, lambda path, rows: write_csv(path, rows, fields), rows)):
        if not path:
            continue
        try:
            writer(path, data)
        except OSError as exc:
            msgs.warn(msgs.FAILED, error=f"stats output {path}: {exc}")
            ok = False
        else:
            if announce:
                msgs.warn(msgs.STATS_WRITTEN, path=path)
    return ok
