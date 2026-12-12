"""Shape-guarded OpenReview v1 and v2 note parsing.

OpenReview API v2 (``api2.openreview.net``) wraps every ``content`` field in
``{"value": ...}`` while legacy API v1 (``api.openreview.net``) stores plain
values. All parsers here unwrap transparently and degrade malformed nested
fields to ``None`` or ``[]`` so untyped JSON never escapes as an unhandled
``AttributeError`` or ``TypeError``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from ..util.jsonshape import as_dict, as_int, non_empty_str, str_list

FORUM_URL = "https://openreview.net/forum?id={}"

# 4-digit publication year in a venue string or venueid (e.g. "ICLR 2025 Poster").
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")

# Plausible epoch-millisecond bounds (1970..2100) for cdate/pdate/odate timestamps.
_MIN_EPOCH_MS = 0
_MAX_EPOCH_MS = 4_102_444_800_000


def unwrap_field(value: Any) -> Any:
    """Unwrap an OpenReview v2 ``{"value": x}`` envelope, or pass a v1 value through."""
    if isinstance(value, dict) and "value" in value:
        return value["value"]
    return value


def _content_str(content: dict[str, Any], key: str) -> str | None:
    return non_empty_str(unwrap_field(content.get(key)))


def _content_strs(content: dict[str, Any], key: str) -> list[str]:
    return str_list(unwrap_field(content.get(key)))


def is_dblp_note(note: dict[str, Any], venueid: str | None = None) -> bool:
    """Whether *note* is a mirrored DBLP record rather than a native OpenReview submission."""
    domain = non_empty_str(note.get("domain"))
    if domain is not None and "dblp.org" in domain.lower():
        return True
    if venueid is not None and "dblp.org" in venueid.lower():
        return True
    inv = non_empty_str(note.get("invitation"))
    if inv is not None and "dblp.org" in inv.lower():
        return True
    return any("dblp.org" in entry.lower() for entry in str_list(note.get("invitations")))


def _year_from_text(text: str | None) -> int | None:
    if text is None:
        return None
    match = _YEAR_RE.search(text)
    return int(match.group(1)) if match else None


def _year_from_epoch_ms(value: Any) -> int | None:
    ms = as_int(value)
    if ms is None or ms < _MIN_EPOCH_MS or ms > _MAX_EPOCH_MS:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).year


def extract_year(
    note: dict[str, Any],
    venue: str | None = None,
    venueid: str | None = None,
) -> int | None:
    """Extract publication year, preferring venue/venueid over timestamp fallbacks.

    ``cdate`` is submission time (often the year before the conference), so the
    venue string and ``pdate`` (publication/decision timestamp) take precedence.
    """
    for candidate in (venue, venueid):
        if (year := _year_from_text(candidate)) is not None:
            return year
    for ts_key in ("pdate", "odate", "cdate"):
        if (year := _year_from_epoch_ms(note.get(ts_key))) is not None:
            return year
    return None


def parse_note(raw: Any) -> dict[str, Any] | None:
    """Parse one OpenReview v1 or v2 note into a normalized record, or ``None`` if unusable."""
    if not isinstance(raw, dict):
        return None
    raw_id = non_empty_str(raw.get("id"))
    openreview_id = raw_id.strip() if raw_id is not None else ""
    if not openreview_id:
        return None

    content = as_dict(raw.get("content"))
    venue = _content_str(content, "venue")
    venueid = _content_str(content, "venueid")
    forum = non_empty_str(raw.get("forum")) or openreview_id

    return {
        "openreview_id": openreview_id,
        "forum": forum,
        "title": _content_str(content, "title"),
        "authors": _content_strs(content, "authors"),
        "abstract": _content_str(content, "abstract"),
        "venue": venue,
        "venueid": venueid,
        "year": extract_year(raw, venue=venue, venueid=venueid),
        "url": FORUM_URL.format(openreview_id),
        "has_pdf": _content_str(content, "pdf") is not None,
        "is_dblp": is_dblp_note(raw, venueid=venueid),
        "bibtex": _content_str(content, "_bibtex"),
    }


def parse_search_response(data: Any) -> dict[str, Any] | None:
    """Validate and parse an OpenReview ``/notes/search`` payload, or ``None`` on wrong shape."""
    if not isinstance(data, dict):
        return None
    raw_notes = data.get("notes")
    if not isinstance(raw_notes, list):
        return None

    raw_count = as_int(data.get("count"))
    total_results = raw_count if raw_count is not None and raw_count >= 0 else 0

    notes = [parsed for item in raw_notes if (parsed := parse_note(item)) is not None]
    return {
        "total_results": total_results,
        "notes": notes,
    }
