"""The sections cache: read it, refresh it when the markdown drifted, drop it.

One JSON entry per paper, keyed by :func:`stems.sections_key` and checksummed
against the markdown it describes, so a manual edit shows up on the next read.

**Invariant: an entry carries all four of ``sections``, ``sections_detected``,
``markdown_checksum`` and ``conversion_mode``**, only the last nullable. A
missing ``sections`` or ``sections_detected`` re-parses; a wrong one reaches the
agent as truth. New writers go through :func:`store_markdown_and_index`.

The per-paper ``sections_lock`` serialises re-parses and every unlink of the
markdown/index pair. Every unlinker holds it, so a reader that has it can trust
a successful read for the rest of its call.
"""

import asyncio
import contextlib
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from ..net import stats
from ..store import atomic, cache
from ..store.stems import checksum_text, markdown_path, sections_key, sections_key_for_stem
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
    """Provenance of this paper's cached markdown, or ``None`` if unrecorded.

    ``"full"`` / ``"fast"`` for converter output, ``"html"`` / ``"jats"`` for a
    provider's own markup, ``"imported"`` for a file an
    operator handed to ``import_paper``, ``None`` for an entry predating the
    field or no entry at all — including an index deleted by hand: nothing
    recorded, nothing to protect. The named read for callers deciding whether
    they may replace the markdown — ``tools/pipeline``'s download cascade is
    the one, and it must not reach into the sections cache itself. Caller holds
    :func:`sections_lock`, as :func:`drop_derived` requires.
    """
    entry = cache.get(namespace, "sections", sections_key(canonical), count=False)
    if entry is None:
        return None
    mode = entry.get("conversion_mode")
    return mode if isinstance(mode, str) else None


def read_sections_entry(namespace: str, stem: str) -> dict[str, Any] | None:
    """Read a paper's sections index entry by on-disk *stem*, or ``None``.

    Looked up via :func:`sections_key_for_stem` without counting a cache hit.
    """
    entry = cache.get(namespace, "sections", sections_key_for_stem(stem), count=False)
    return entry if isinstance(entry, dict) else None


def recorded_canonical_id(namespace: str, stem: str) -> str | None:
    """Return the exact ``canonical_id`` recorded in a paper's sections index, or ``None``.

    Looked up by *stem* (via :func:`sections_key_for_stem`) so callers that only
    have an on-disk filename can recover the pre-sanitized identifier without
    ambiguity when a DOI or manual label contains both ``/`` and ``_``.
    """
    return sections_summary(namespace, stem)[0]


def sections_summary(
    namespace: str, stem: str, *, include_markdown_stats: bool = True
) -> tuple[str | None, str | None, int | None]:
    """Return ``(canonical_id, conversion_mode, total_approx_tokens)`` from the sections index."""
    entry = read_sections_entry(namespace, stem)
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
    """Carry a section index entry onto a re-filed paper's new key, verbatim.

    The key changed, the bytes did not. Re-deriving would reset
    ``conversion_mode`` to ``None``, losing the marker that keeps markdown a PDF did
    not produce out of ``tools/pipeline``'s download cascade.

    Not a third assembler: it copies a *complete* entry, only onto an empty
    destination. Keyed by the source *stem*, which is what the caller found on
    disk. Caller holds the destination's :func:`sections_lock`.
    """
    entry = read_sections_entry(src_namespace, src_stem)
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
    """Return the async lock guarding one paper's markdown/section-index pair.

    **Invariant: one live lock per paper, for as long as anyone holds it.** A
    caller's ``async with`` holds a reference, and so does a waiter parked inside
    ``acquire()`` — so the entry cannot be dropped and recreated underneath
    either, and two callers can never end up on two different Locks. Bounding
    this map by count instead is what breaks that: between ``release()`` and a
    queued waiter resuming, ``locked()`` reads False, so an eviction pass sees a
    lock that is about to be entered as free.
    """
    key = (namespace, canonical)
    lock = _section_locks.get(key)
    if lock is None:
        # setdefault: two Locks for one paper is mutual exclusion silently dropped.
        lock = _section_locks.setdefault(key, asyncio.Lock())
    return lock


def _read_markdown(md_path: Path) -> str | None:
    """Read cached markdown as UTF-8, or ``None`` if it isn't there or is unreadable.

    No ``exists()`` ahead of it: a concurrent ``drop_derived`` fits through the
    gap, and the answer is the same either way.
    """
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
    """Write markdown to the cache and store its section index.

    The entry writer every other module goes through, so an entry can never be
    built with a key missing (``reparse_sections_locked`` is the only other
    assembler). ``mode`` is provenance: ``"full"`` / ``"fast"`` for converter
    output, ``"html"`` / ``"jats"`` for a provider's own markup, ``"imported"``
    for a file that never ran through one. Takes the
    markdown verbatim — post-processing is the caller's, since what is right for
    converter output is wrong for a file an operator wrote.

    A write the cache refuses returns an error dict rather than raising: nothing
    above this catches it, so the alternative reaches the agent as a protocol
    error instead of the vocabulary every other failure here speaks.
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
    return {
        "markdown_path": str(md_path),
        "sections": sections,
        "sections_detected": detected,
        "cached": False,
        "conversion_mode": mode,
    }
