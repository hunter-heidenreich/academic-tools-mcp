"""The sections cache: read, refresh on markdown drift, and drop.

One JSON entry per paper (keyed by :func:`stems.sections_key`, checksummed against
the markdown). Required keys are ``sections``, ``sections_detected``,
``markdown_checksum``, and ``conversion_mode`` (nullable), plus ``canonical_id``
written by new entries. ``sections_lock`` serializes re-parses and unlinks.
"""

import asyncio
import contextlib
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ..net import stats
from ..store import atomic, cache
from ..store.stems import checksum_text, markdown_path, sections_key
from .sections import parse_sections_and_detect

# The four-key invariant above, as a value: a partial entry carried onto a new
# key would read there as complete.
_ENTRY_KEYS = frozenset({"sections", "sections_detected", "markdown_checksum", "conversion_mode"})


def drop_derived(namespace: str, canonical: str) -> None:
    """Drop a paper's converted markdown and its section index.

    Both halves, always: dropping one leaves a reader matching a checksum
    against bytes that no longer exist. Best-effort, so a file that survives
    still loses its index. Caller must hold :func:`sections_lock`.
    """
    with contextlib.suppress(OSError):
        markdown_path(namespace, canonical).unlink()
    cache.invalidate(namespace, "sections", sections_key(canonical))


def recorded_conversion_mode(namespace: str, canonical: str) -> str | None:
    """Return cached markdown provenance (``full``/``fast``/``html``/``jats``/``imported``), or ``None``.

    Caller must hold :func:`sections_lock`.
    """
    entry = cache.get(namespace, "sections", sections_key(canonical), count=False)
    raw = entry.get("conversion_mode") if entry is not None else None
    return raw if isinstance(raw, str) else None


def recorded_canonical_id(namespace: str, stem: str) -> str | None:
    """Return the exact ``canonical_id`` recorded in a paper's sections index, or ``None``."""
    return sections_summary(namespace, stem, include_markdown_stats=False)[0]


def sections_summary(
    namespace: str, stem: str, *, include_markdown_stats: bool = True
) -> tuple[str | None, str | None, int | None]:
    """Return ``(canonical_id, conversion_mode, total_approx_tokens)`` from the sections index."""
    entry = cache.get(namespace, "sections", stem, count=False)
    if entry is None:
        return None, None, None
    raw_cid = entry.get("canonical_id")
    cid = raw_cid if isinstance(raw_cid, str) and raw_cid else None
    if not include_markdown_stats:
        return cid, None, None
    raw_mode = entry.get("conversion_mode")
    mode = raw_mode if isinstance(raw_mode, str) else None
    raw_sections = entry.get("sections")
    tokens = (
        sum(int(s.get("approx_tokens", 0)) for s in raw_sections if isinstance(s, dict))
        if isinstance(raw_sections, list)
        else None
    )
    return cid, mode, tokens


def rekey_sections(
    src_namespace: str, src_stem: str, dst_namespace: str, dst_canonical: str
) -> bool:
    """Copy a complete section index entry onto an empty destination key, preserving ``conversion_mode``.

    Caller must hold the destination's :func:`sections_lock`.
    """
    entry = cache.get(src_namespace, "sections", src_stem, count=False)
    if entry is None or not entry.keys() >= _ENTRY_KEYS:
        return False

    dst_key = sections_key(dst_canonical)
    if cache.get(dst_namespace, "sections", dst_key, count=False) is not None:
        return False

    updated = dict(entry)
    if "canonical_id" in updated:
        updated["canonical_id"] = dst_canonical
    cache.put(dst_namespace, "sections", dst_key, updated)
    return True


# Weakly held: an entry lives exactly as long as someone holds the lock.
_section_locks: "WeakValueDictionary[tuple[str, str], asyncio.Lock]" = WeakValueDictionary()


def sections_lock(namespace: str, canonical: str) -> asyncio.Lock:
    """Return the per-paper async lock guarding markdown and its section index.

    Backed by ``WeakValueDictionary`` so the lock stays alive while any holder or
    waiter references it (avoiding count-based eviction racing ``release()``).
    """
    key = (namespace, canonical)
    lock = _section_locks.get(key)
    if lock is None:
        # setdefault: two Locks for one paper is mutual exclusion silently dropped.
        lock = _section_locks.setdefault(key, asyncio.Lock())
    return lock


def _read_markdown(md_path: Path) -> str | None:
    """Read cached markdown as UTF-8, or ``None`` if missing or unreadable."""
    try:
        return md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _put_sections_entry(
    namespace: str,
    canonical: str,
    *,
    sections: list[dict[str, Any]],
    detected: bool,
    checksum: str,
    mode: str | None,
) -> dict[str, Any]:
    """Write a complete 5-key sections index entry and return it."""
    payload: dict[str, Any] = {
        "sections": sections,
        "sections_detected": detected,
        "markdown_checksum": checksum,
        "conversion_mode": mode,
        "canonical_id": canonical,
    }
    cache.put(namespace, "sections", sections_key(canonical), payload)
    return payload


async def reparse_sections_locked(
    namespace: str,
    canonical: str,
    md_path: Path,
    *,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """The entry for a converted paper, re-parsed if stale, or None if gone.

    **The caller MUST already hold the per-paper ``sections_lock``.**
    ``force_refresh`` drops the index but keeps ``conversion_mode``: the
    markdown is unchanged, so what converted it is too.
    """
    # Read before the invalidate, or force_refresh has no mode left to keep.
    # count=False: this served no upstream lookup.
    cached = cache.get(namespace, "sections", sections_key(canonical), count=False)
    if force_refresh:
        cache.invalidate(namespace, "sections", sections_key(canonical))

    text = await asyncio.to_thread(_read_markdown, md_path)
    if text is None:
        return None
    current_checksum = checksum_text(text)

    if cached is not None and not force_refresh:
        stored_checksum = cached.get("markdown_checksum")
        if (
            stored_checksum is not None
            and stored_checksum == current_checksum
            and cached.get("sections") is not None
            # Re-parse rather than default: a guess would reach the agent as truth.
            and cached.get("sections_detected") is not None
        ):
            return cached

    # A re-parse is no new evidence about what converted the file.
    recorded_mode = cached.get("conversion_mode") if cached is not None else None

    sections, detected = await asyncio.to_thread(parse_sections_and_detect, text)
    return _put_sections_entry(
        namespace,
        canonical,
        sections=sections,
        detected=detected,
        checksum=current_checksum,
        mode=recorded_mode,
    )


async def get_or_parse_sections(
    namespace: str, canonical: str, *, force_refresh: bool = False
) -> dict[str, Any] | None:
    """Public sections accessor: :func:`reparse_sections_locked` under the lock.

    ``None`` when the paper isn't converted.
    """
    md_path = markdown_path(namespace, canonical)
    async with sections_lock(namespace, canonical):
        return await reparse_sections_locked(
            namespace, canonical, md_path, force_refresh=force_refresh
        )


def store_markdown_and_index(
    namespace: str,
    canonical: str,
    md_path: Path,
    markdown: str,
    mode: str,
) -> dict[str, Any]:
    """Write markdown verbatim to the cache, index its sections, and return a conversion response.

    Returns a retryable error dict instead of raising on write failures.
    """
    try:
        atomic.write_text(md_path, markdown)
    except (OSError, UnicodeEncodeError):
        # The message names no path: it is the cache's, and only key *names* are
        # filtered on the way out.
        stats.incr(namespace, "cache_write_failures")
        return {
            "error": "Could not write the converted markdown to the cache. "
            "The cache directory may be full, read-only, or missing.",
            "retryable": True,
            "conversion_mode": mode,
        }

    sections, detected = parse_sections_and_detect(markdown)
    _put_sections_entry(
        namespace,
        canonical,
        sections=sections,
        detected=detected,
        checksum=checksum_text(markdown),
        mode=mode,
    )
    return conversion_response(md_path, sections, detected, mode, cached=False)


def conversion_response(
    md_path: Path,
    sections: list[dict[str, Any]],
    sections_detected: bool,
    conversion_mode: str | None,
    *,
    cached: bool,
) -> dict[str, Any]:
    """Build the uniform conversion response shared by fresh and cached paths."""
    return {
        "markdown_path": str(md_path),
        "sections": sections,
        "sections_detected": sections_detected,
        "cached": cached,
        "conversion_mode": conversion_mode,
    }
