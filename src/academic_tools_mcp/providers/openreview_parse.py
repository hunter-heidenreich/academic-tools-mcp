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
from urllib.parse import parse_qs, urlsplit

from ..util.jsonshape import as_dict, as_int, non_empty_str, str_list

FORUM_URL = "https://openreview.net/forum?id={}"

# OpenReview forum/note IDs are case-sensitive alphanumeric tokens with _ or -.
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_PREFIX_RE = re.compile(r"^openreview:(.+)$", re.IGNORECASE)
_OPENREVIEW_HOSTS = frozenset({"openreview.net", "www.openreview.net"})
_OPENREVIEW_PATHS = frozenset({"/forum", "/pdf"})

# 4-digit publication year in a venue string or venueid (e.g. "ICLR 2025 Poster").
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")

# Plausible epoch-millisecond bounds (1970..2100) for cdate/pdate/odate timestamps.
_MIN_EPOCH_MS = 0
_MAX_EPOCH_MS = 4_102_444_800_000


def extract_openreview_id(identifier: str) -> str | None:
    """Extract a case-preserved OpenReview forum/note ID from a prefixed ID or URL, or ``None``.

    Accepts ``openreview:<id>`` and ``https://openreview.net/{forum,pdf}?id=<id>``.
    Never accepts bare IDs so freeform ``import_paper`` labels are never claimed.
    """
    text = identifier.strip()
    if not text:
        return None
    if match := _PREFIX_RE.match(text):
        candidate = match.group(1).strip()
        return candidate if _ID_RE.match(candidate) else None

    if "openreview.net" not in text.lower():
        return None
    url = text if "://" in text else f"https://{text}"
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in _OPENREVIEW_HOSTS:
        return None
    if parts.path.rstrip("/") not in _OPENREVIEW_PATHS:
        return None
    ids = parse_qs(parts.query).get("id")
    if not ids:
        return None
    candidate = ids[0].strip()
    return candidate if _ID_RE.match(candidate) else None


def is_openreview_id(identifier: str) -> bool:
    """Whether *identifier* is a recognized ``openreview:<id>`` or OpenReview forum/PDF URL."""
    return extract_openreview_id(identifier) is not None


def canonical_key(identifier: str) -> str:
    """Return the bare case-sensitive OpenReview ID for *identifier*."""
    extracted = extract_openreview_id(identifier)
    return extracted if extracted is not None else identifier.strip()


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
        "authorids": _content_strs(content, "authorids"),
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


def _iso_date_from_epoch_ms(value: Any) -> str | None:
    ms = as_int(value)
    if ms is None or ms < _MIN_EPOCH_MS or ms > _MAX_EPOCH_MS:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")


def _note_invitations(note: dict[str, Any]) -> list[str]:
    invs = str_list(note.get("invitations"))
    if (single := non_empty_str(note.get("invitation"))) is not None:
        invs = [*invs, single]
    return invs


def _has_invitation(invs: list[str], *needles: str) -> bool:
    lowered = [inv.lower() for inv in invs]
    return any(needle in inv for inv in lowered for needle in needles)


def _score_value(content: dict[str, Any], *keys: str) -> str | int | float | None:
    for key in keys:
        val = unwrap_field(content.get(key))
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)):
            return val
        if (text := non_empty_str(val)) is not None:
            return text
    return None


def _first_str(content: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        if (text := _content_str(content, key)) is not None:
            return text
    return None


def _parse_review_note(note: dict[str, Any]) -> dict[str, Any]:
    content = as_dict(note.get("content"))
    return {
        "review_id": non_empty_str(note.get("id")),
        "date": _iso_date_from_epoch_ms(note.get("cdate")),
        "rating": _score_value(content, "rating", "recommendation", "overall_recommendation"),
        "confidence": _score_value(content, "confidence"),
        "soundness": _score_value(content, "soundness"),
        "presentation": _score_value(content, "presentation"),
        "contribution": _score_value(content, "contribution"),
        "summary": _first_str(content, "summary", "summary_of_the_paper", "claims_and_evidence"),
        "strengths": _first_str(
            content,
            "strengths",
            "strength_and_weaknesses",
            "strengths_and_weaknesses",
            "main_review",
            "review",
        ),
        "weaknesses": _first_str(content, "weaknesses", "requested_changes"),
        "questions": _first_str(content, "questions"),
    }


def parse_forum_reviews(raw_notes: Any, forum_id: str) -> dict[str, Any] | None:
    """Parse child notes of an OpenReview forum into decision, reviews, and thread counts."""
    if not isinstance(raw_notes, list):
        return None

    decision: str | None = None
    meta_review: str | None = None
    reviews: list[dict[str, Any]] = []
    rebuttal_count = 0
    comment_count = 0

    for item in raw_notes:
        if not isinstance(item, dict):
            continue
        if non_empty_str(item.get("id")) == forum_id:
            continue
        invs = _note_invitations(item)
        content = as_dict(item.get("content"))

        if _has_invitation(invs, "decision", "meta_review", "metareview"):
            if decision is None:
                decision = _first_str(content, "decision", "recommendation")
            if meta_review is None:
                meta_review = _first_str(content, "comment", "metareview", "meta_review")
        elif _has_invitation(invs, "official_review") or (
            _has_invitation(invs, "/review")
            and not _has_invitation(invs, "ethics", "comment", "rebuttal")
        ):
            reviews.append(_parse_review_note(item))
        elif _has_invitation(invs, "rebuttal"):
            rebuttal_count += 1
        elif _has_invitation(invs, "comment"):
            comment_count += 1

    return {
        "openreview_id": forum_id,
        "url": FORUM_URL.format(forum_id),
        "decision": decision,
        "meta_review": meta_review,
        "review_count": len(reviews),
        "reviews": reviews,
        "rebuttal_count": rebuttal_count,
        "comment_count": comment_count,
    }
