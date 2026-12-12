"""OpenReview API client: anonymous forum search across API v2 (2024+) and v1 (pre-2024).

``api2.openreview.net/notes/search`` (20 req/min) serves modern venues (ICLR 2024+,
COLM, TMLR, etc.) and ``api.openreview.net/notes/search`` (5 req/min) serves legacy
venues (ICLR 2017–2023). Both endpoints accept ``source=forum`` anonymously without
credentials; ID-based note lookups remain behind OpenReview's auth wall.
"""

from __future__ import annotations

from typing import Any, Literal

import httpx

from ..net import clients
from ..net.throttle import SubGap, Throttle
from ..store import cache, singleflight
from ..util import config, useragent
from . import fetch
from .openreview_parse import (
    FORUM_URL,
    extract_year,
    is_dblp_note,
    parse_note,
    parse_search_response,
    unwrap_field,
)

__all__ = [
    "FORUM_URL",
    "LABEL",
    "MAX_SEARCH_LIMIT",
    "NAMESPACE",
    "ApiVersion",
    "SearchField",
    "extract_year",
    "is_dblp_note",
    "parse_note",
    "parse_search_response",
    "search_notes",
    "unwrap_field",
]

NAMESPACE = "openreview"
LABEL = "OpenReview"

_V2_BASE_URL = "https://api2.openreview.net"
_V1_BASE_URL = "https://api.openreview.net"

ApiVersion = Literal["v2", "v1"]
SearchField = Literal["all", "title", "authors", "abstract"]

# Upstream allows up to 1000; cap at 25 to keep triage responses lean.
MAX_SEARCH_LIMIT = 25

# Search rankings shift as venues release decisions; 1 day makes repeated queries free.
_SEARCH_TTL_SECONDS = 86400.0
# Warmed per-note records (used by future ID-based lookups).
_NOTE_TTL_SECONDS = 7 * 86400.0


def _get_client() -> httpx.AsyncClient:
    """The pooled AsyncClient. Configured here or nowhere — see ``clients.get_client``."""
    return clients.get_client(
        NAMESPACE,
        headers=useragent.headers(config.get("OPENREVIEW_MAILTO")),
        timeout=30.0,
    )


_single_flight = singleflight.SingleFlight()

# 90% of documented anonymous v2 /notes/search allowance (20 req/min).
_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    max_concurrent=1,
    min_gap_seconds=60.0 / (20 * 0.9),
    max_pending=3,
)

# 90% of documented anonymous v1 /notes/search allowance (5 req/min).
_v1_gap = SubGap(_throttle, min_gap_seconds=60.0 / (5 * 0.9))


async def _throttled_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at the v2 search rate. Url-only: ``_get_client`` configures the client."""
    return await _throttle.get(_get_client(), url, **kwargs)


async def _throttled_v1_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at the slower v1 search rate, then through the shared slot."""
    return await _v1_gap.get(_get_client(), url, **kwargs)


def _warm_notes(record: dict[str, Any]) -> None:
    """Warm ``.cache/openreview/notes/`` for non-DBLP hits without overwriting existing entries."""
    for note in record.get("notes", []):
        if not isinstance(note, dict) or note.get("is_dblp"):
            continue
        cid = note.get("openreview_id")
        if not isinstance(cid, str) or not cid:
            continue
        if (
            cache.get(NAMESPACE, "notes", cid, max_age_seconds=_NOTE_TTL_SECONDS, count=False)
            is None
        ):
            cache.put(NAMESPACE, "notes", cid, note)


async def search_notes(
    query: str,
    *,
    field: SearchField = "all",
    api_version: ApiVersion = "v2",
    limit: int = 10,
    offset: int = 0,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Search OpenReview forum submissions anonymously on v2 (2024+) or v1 (pre-2024).

    Always passes ``source=forum`` so reviews and comments are excluded upstream.
    Caches search pages for 1 day and warms per-note cache entries for non-DBLP hits.
    """
    term = query.strip()
    if not term:
        return {"total_results": 0, "notes": []}

    clamped_limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    clamped_offset = max(0, offset)
    base_url = _V2_BASE_URL if api_version == "v2" else _V1_BASE_URL
    getter = _throttled_get if api_version == "v2" else _throttled_v1_get

    params: dict[str, str | int] = {
        "term": term,
        "source": "forum",
        "limit": clamped_limit,
        "offset": clamped_offset,
    }
    if field != "all":
        params["content"] = field

    canonical = f"{api_version}|{field}|{clamped_limit}|{clamped_offset}|{term.lower()}"
    return await fetch.cached_json_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity="searches",
        canonical=canonical,
        positive_ttl=_SEARCH_TTL_SECONDS,
        fetch_response=lambda: getter(f"{base_url}/notes/search", params=params),
        parse=parse_search_response,
        not_found_error=f"OpenReview search endpoint not found for query: {term}",
        on_stored=_warm_notes,
        force_refresh=force_refresh,
    )
