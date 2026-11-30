"""wiki_write: create or UPSERT a wiki page with correct frontmatter."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
from pathlib import Path

from ..core import ToolContext, coerce_value
from ..reads import require_read
from ..sanitize import int_or_default, text_or_default
from .helpers import KIND_FOLDER, KIND_TAG, KIND_TYPE, resolve_vault, slugify, today, vault_lock

# Words that don't carry identity — strip before comparing slugs, so
# "chain-of-draft" and "chain-of-draft-prompting" collapse to {chain, draft}.
_DEDUP_STOP = frozenset({
    "the", "a", "an", "of", "and", "or", "for", "to", "in", "on", "with", "by",
    "method", "methods", "technique", "techniques", "prompting", "approach",
    "approaches", "style", "pattern", "patterns", "model", "models", "system",
    "systems", "spec", "specs", "specification", "specifications", "sheet",
    "json", "md", "pdf", "txt", "page", "pages",
})


def _meaningful_tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[-_\s]+", text.lower())
            if t and len(t) > 2 and t not in _DEDUP_STOP}


def _find_near_matches(folder: Path, target_slug: str) -> list[Path]:
    """Existing pages whose slug shares ≥60% of meaningful tokens with target,
    or whose stem is a substring of target (or vice-versa). Catches
    dayton-dcs165-4 vs dayton-dcs165-4-specs and chain-of-draft vs
    chain-of-draft-prompting BEFORE a duplicate gets written."""
    if not folder.is_dir():
        return []
    target_tokens = _meaningful_tokens(target_slug)
    candidates: list[Path] = []
    for page in folder.glob("*.md"):
        stem = page.stem
        if stem == target_slug:
            continue
        if target_slug in stem or stem in target_slug:
            candidates.append(page)
            continue
        stem_tokens = _meaningful_tokens(stem)
        if not stem_tokens or not target_tokens:
            continue
        overlap = len(target_tokens & stem_tokens)
        smaller = min(len(target_tokens), len(stem_tokens))
        if smaller and overlap / smaller >= 0.6:
            candidates.append(page)
    return candidates


def wiki_write(
    vault: str,
    kind: str,
    body: str,
    slug: str = "",
    title: str = "",
    tags: str = "",
    source: str = "",
    confidence: str = "",
    source_count: int = 1,
    overwrite: bool = False,
    override_dedup: bool = False,
    context: ToolContext = None,
) -> str:
    assert context is not None
    raw_kind = kind
    kind = text_or_default(kind)
    body = text_or_default(body)
    slug = text_or_default(slug)
    title = text_or_default(title)
    tags = text_or_default(tags)
    source = text_or_default(source)
    confidence = text_or_default(confidence)
    source_count = int_or_default(source_count, 1, minimum=1)
    overwrite = coerce_value(overwrite, "boolean")
    override_dedup = coerce_value(override_dedup, "boolean")
    k = kind.strip().lower()
    if k not in KIND_FOLDER:
        return f"ERROR: kind must be source|entity|concept|synthesis (got {raw_kind!r})"
    vp = resolve_vault(vault, context)
    # A blank vault resolves to the process working directory (and so does an
    # explicit "."), which would write pages and the lock file into the tree js
    # is running in. An explicit path is a deliberate choice even when it
    # resolves to the working directory, so only the spelling is refused.
    raw_vault = text_or_default(vault).strip()
    if not raw_vault or Path(raw_vault) == Path("."):
        return (
            f"ERROR: vault must name a vault directory, not {vault!r}; a blank or "
            "'.' vault would write into the working directory"
        )
    if not vp.is_dir():
        return f"ERROR: no vault at {vp}"
    s = slugify(slug or title)
    ptype = KIND_TYPE[k]
    tag_list = [KIND_TAG[ptype]] + [t.strip() for t in tags.split(",") if t.strip()]
    fm = ["---", f"type: {ptype}", f"tags: {json.dumps(tag_list, ensure_ascii=False)}"]
    if ptype == "source-summary" and source:
        fm.append(f"source: {json.dumps(source, ensure_ascii=False)}")
    if ptype == "concept" and confidence:
        fm.append(f"confidence: {json.dumps(confidence, ensure_ascii=False)}")
    if ptype in ("entity", "concept"):
        fm.append(f"source_count: {source_count}")
    fm.append(f"date_updated: {today()}")
    fm.append("---")
    head = f"# {title}" if title else f"# {s}"
    content = "\n".join(fm) + "\n\n" + head + "\n\n" + body.strip() + "\n"
    try:
        with vault_lock(vp, context):
            folder = context.resolve_path(vp / KIND_FOLDER[k], write=True)
            page = context.resolve_path(folder / f"{s}.md", write=True)
            with context.editing(page):
                folder.mkdir(exist_ok=True)
                existed = page.exists()
                if existed and not overwrite:
                    return (f"EXISTS: {page} already exists. Read it, merge (keep old content, add the new "
                            f"link, bump source_count), then call again with overwrite=true. This prevents clobber.")
                if existed:
                    content_hash = hashlib.sha256(page.read_bytes()).hexdigest()[:16]
                    guard = require_read(context, page, "overwrite it", content_hash=content_hash)
                    if guard:
                        return guard

                # Entity and concept slugs are checked under the vault lock so
                # concurrent writers see every page already published.
                if not existed and not override_dedup and k in ("entity", "concept"):
                    near = _find_near_matches(folder, s)
                    if near:
                        listed = "\n  ".join(str(p) for p in near[:5])
                        return (f"NEAR-MATCH: existing page(s) likely cover this same {k}:\n  {listed}\n"
                                f"Read the closest one, UPSERT into IT (add the new source link, bump "
                                f"source_count, merge body) with overwrite=true.\n"
                                f"Only pass override_dedup=true if you are CERTAIN this is a genuinely "
                                f"distinct {k} that just shares vocabulary.")
                context.snapshot(page)
                data = content.encode("utf-8")
                staged = page.with_name(f".{page.name}.{secrets.token_hex(8)}.tmp")
                try:
                    with staged.open("xb") as stream:
                        stream.write(data)
                    if existed:
                        shutil.copymode(page, staged)
                    staged.replace(page)
                finally:
                    staged.unlink(missing_ok=True)
                # This context wrote every byte, so its next UPSERT needs no read.
                written_hash = hashlib.sha256(data).hexdigest()[:16]
                context.reads.replace(page, written_hash, [], len(content.splitlines()), whole_file=True)
                context.reads.remember_content(page, written_hash, data)
    except OSError as exc:
        return f"ERROR: {exc}"
    return f"{'overwrote' if existed else 'wrote'} {page} (type: {ptype})"
