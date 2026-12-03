"""Turn-stat aggregation + JSON/CSV emit for --bench and --stats-json/--stats-csv.

A "turn" is one user prompt run to completion; it makes one or more model calls
(extra calls when the model uses tools). run_turn fills a per-call list of dicts
(see its `call_stats` param); `summarize_calls` folds those into one row.
"""

from __future__ import annotations

import contextlib
import csv
import json
import os
import secrets
from pathlib import Path
from typing import Any

from . import messages as msgs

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

# A --bench row's CSV columns: the agent it ran and whether it continued a
# benchmark an earlier run of the same run left unfinished.
BENCH_ROW_FIELDS = (*ROW_FIELDS, "agent", "resumed")


def _round(value: float | None) -> float | None:
    return round(value, 4) if isinstance(value, (int, float)) else None


def summarize_calls(call_stats: list[dict], *, wall_s: float | None = None) -> dict[str, Any]:
    """Fold a turn's per-call records into one summary row.

    ttft is the first call that produced a visible-text token (a tool-first turn
    streams no text on call 1, so we fall to the first call that did). All token
    counts are cumulative across the turn's calls — prompt_tokens, cached_tokens,
    and output_tokens share one denominator so their ratios stay meaningful.
    stream_s sums stream time; tok_per_s is total output over total stream time
    (generation throughput, tool gaps excluded).
    """
    stream_s = sum((c.get("stream_s") or 0.0) for c in call_stats)
    output_tokens = sum(int(c.get("output_tokens") or 0) for c in call_stats)
    prompt_tokens = sum(int(c.get("prompt_tokens") or 0) for c in call_stats)
    cached_tokens = sum(int(c.get("cached_tokens") or 0) for c in call_stats)
    ttft = next((c.get("ttft_s") for c in call_stats if c.get("ttft_s") is not None), None)
    return {
        "calls": len(call_stats),
        "ttft_s": _round(ttft),
        "wall_s": _round(wall_s),
        "stream_s": _round(stream_s),
        "output_tokens": output_tokens,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "tok_per_s": _round(output_tokens / stream_s) if stream_s > 0 else 0.0,
        "finish_reason": call_stats[-1].get("finish_reason") if call_stats else None,
    }


@contextlib.contextmanager
def _staging(path: str | Path):
    target = Path(path).resolve(strict=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Created as an ordinary new file (0666 less the umask), unlike mkstemp's 0600.
    temporary = target.parent / f".stats-{secrets.token_hex(16)}.tmp"
    os.close(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666))
    try:
        yield temporary
        if target.exists():
            temporary.chmod(target.stat().st_mode & 0o7777)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: str | Path, payload: dict) -> None:
    with _staging(path) as temporary:
        temporary.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


def write_csv(path: str | Path, rows: list[dict], fields: tuple[str, ...] = ROW_FIELDS) -> None:
    with _staging(path) as temporary:
        with open(temporary, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(fields), extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({k: row.get(k) for k in fields})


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
