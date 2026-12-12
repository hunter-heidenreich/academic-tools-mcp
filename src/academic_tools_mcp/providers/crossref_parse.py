"""Pure identifier normalization and response-parsing helpers for Crossref."""

import re
from typing import Any

from ..util import doinorm, textnorm
from ..util.jsonshape import (
    as_dict,
    as_int,
    as_str,
    dict_list as _dicts,
    non_empty_str,
    str_or_none as _str_or_none,
)

canonical_doi = doinorm.canonical


def author_name(author: Any) -> str:
    """Join a Crossref author entry's ``given``/``family`` (or organisation ``name``)."""
    if not isinstance(author, dict):
        return ""
    given = non_empty_str(author.get("given"))
    if family := non_empty_str(author.get("family")):
        return f"{given} {family}".strip() if given else family
    return as_str(author.get("name"))


def institution_name(institution: Any) -> str:
    """Extract the awarding institution's name from a Crossref ``institution`` value, or ``""``."""
    if isinstance(institution, list):
        # First *named* entry: a place-only entry ahead of it is a real deposit.
        return next((found for entry in institution if (found := institution_name(entry))), "")
    if isinstance(institution, str):
        return institution
    return as_str(as_dict(institution).get("name"))


# A structured abstract's section titles are content ("Background", "Methods"),
# but a lone leading "Abstract" title is the label of the field itself.
_JATS_LABEL_RE = re.compile(r"^\s*abstract[\s:]+", re.IGNORECASE)


def abstract_text(work: dict[str, Any]) -> str | None:
    """Strip JATS markup and any leading ``Abstract`` label from a Crossref abstract."""
    raw = work.get("abstract")
    if not isinstance(raw, str) or not raw:
        return None
    text = textnorm.strip_markup(raw)
    text = _JATS_LABEL_RE.sub("", text, count=1)
    return text or None


# Crossmark update types that withdraw/retract a work (vs amending types like correction/erratum).
RETRACTION_UPDATE_TYPES = frozenset({"retraction", "partial_retraction", "withdrawal", "removal"})


def retracts(update_type: str) -> bool:
    """Return True if ``update_type`` withdraws or retracts a work rather than amending it."""
    return update_type.strip().lower().replace("-", "_") in RETRACTION_UPDATE_TYPES


def updates(work: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract retraction and correction notices from a work's ``updated-by`` list.

    Keeps both publisher and Retraction Watch deposits; ``updated`` retains raw ``date-parts``.
    """
    found = []
    for entry in _dicts(work.get("updated-by")):
        doi = non_empty_str(entry.get("DOI"))
        update_type = _str_or_none(entry.get("type"))
        # Both are required upstream, and a notice missing either is unciteable.
        if doi is None or update_type is None:
            continue
        found.append(
            {
                "doi": canonical_doi(doi),
                "type": update_type,
                "label": _str_or_none(entry.get("label")),
                "source": _str_or_none(entry.get("source")),
                "updated": as_dict(entry.get("updated")),
            }
        )
    return found


def relations(work: dict[str, Any]) -> dict[str, list[str]]:
    """Extract DOI-valued relations by name (e.g. ``is-preprint-of``, ``has-preprint``)."""
    raw = work.get("relation")
    if not isinstance(raw, dict):
        return {}
    found: dict[str, list[str]] = {}
    for name, entries in raw.items():
        if not isinstance(name, str):
            continue
        dois = [
            canonical_doi(rel_id)
            for rel in _dicts(entries)
            if rel.get("id-type") == "doi" and isinstance(rel_id := rel.get("id"), str) and rel_id
        ]
        if dois:
            found[name] = dois
    return found


def _message_of(data: object) -> dict[str, object] | None:
    """Return Crossref's ``message`` dict, or ``None`` for a wrong-shape body."""
    if not isinstance(data, dict):
        return None
    message = data.get("message")
    return message if isinstance(message, dict) else None


# Crossref date fallback order: `posted` is the preprint date, so it answers last.
_DATE_KEYS = ("issued", "published-print", "published-online", "published", "posted")


def work_date(work: dict[str, Any]) -> tuple[int | None, str | None]:
    """Return ``(year, ISO-date)`` from a Crossref work's ``date-parts``, or ``(None, None)``."""
    for key in _DATE_KEYS:
        parts = as_dict(work.get(key)).get("date-parts")
        first = parts[0] if isinstance(parts, list) and parts else []
        if not isinstance(first, list) or not first or (year := as_int(first[0])) is None:
            continue
        segs = [f"{year:04d}"]
        for part in first[1:3]:
            if (num := as_int(part)) is None:
                break
            segs.append(f"{num:02d}")
        return year, "-".join(segs)
    return None, None
