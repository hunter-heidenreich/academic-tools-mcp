"""OpenReview API client: anonymous forum search and authenticated ID lookups.

``api2.openreview.net`` serves modern venues (ICLR 2024+, COLM, TMLR, etc.) and
``api.openreview.net`` serves legacy venues (ICLR 2017–2023). ``/notes/search``
with ``source=forum`` works anonymously on both; ID-based note lookups
(``/notes?id=<id>``) require ``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD``
for ``POST /login`` bearer tokens.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Literal, NamedTuple

import httpx

from ..download import artifact, protocol, streaming
from ..net import clients, http
from ..net.throttle import SubGap, Throttle
from ..store import cache, singleflight, stems
from ..util import config, useragent
from ..util.jsonshape import as_int, non_empty_str
from . import fetch
from .openreview_parse import (
    FORUM_URL,
    canonical_key,
    extract_openreview_id,
    extract_year,
    is_dblp_note,
    is_openreview_id,
    parse_forum_reviews,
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
    "canonical_key",
    "credentials_configured",
    "download_pdf",
    "extract_openreview_id",
    "extract_year",
    "get_forum_reviews",
    "get_note",
    "is_dblp_note",
    "is_openreview_id",
    "parse_forum_reviews",
    "parse_note",
    "parse_search_response",
    "pdf_path",
    "reset_auth",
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
# Per-note records (7d positive TTL, matching bioRxiv/ACL/PwC).
_NOTE_TTL_SECONDS = 7 * 86400.0
# Definitive PDF-download failures negative-cached for 24h (matching ACL / OA).
_DOWNLOAD_NEG_ENTITY = "downloads"
_DOWNLOAD_NEG_TTL_SECONDS = 86400.0
_PDF_TIMEOUT_SECONDS = 60.0
PDF_URL = "https://openreview.net/pdf?id={}"
# Forum reviews / decisions (7d positive TTL, matching per-note records).
_REVIEWS_TTL_SECONDS = 7 * 86400.0
_FORUM_NOTES_LIMIT = 100

# OpenReview caps tokenExpiresIn at 604,800s (7 days); refresh 5 minutes early.
_MAX_TOKEN_TTL_SECONDS = 604_800.0
_DEFAULT_TOKEN_TTL_SECONDS = 6 * 86400.0
_TOKEN_REFRESH_MARGIN_SECONDS = 300.0


class _TokenEntry(NamedTuple):
    token: str
    expires_at: float


_tokens: dict[ApiVersion, _TokenEntry] = {}
_auth_locks: dict[ApiVersion, asyncio.Lock] = {}


def reset_auth() -> None:
    """Clear cached bearer tokens and per-loop auth locks (called by test fixtures)."""
    _tokens.clear()
    _auth_locks.clear()


def credentials_configured() -> bool:
    """Whether both ``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD`` are set."""
    return bool(config.get("OPENREVIEW_USERNAME") and config.get("OPENREVIEW_PASSWORD"))


def _missing_credentials_error() -> dict[str, Any]:
    return {
        "error": (
            f"{LABEL}: credentials not configured. Set OPENREVIEW_USERNAME and "
            "OPENREVIEW_PASSWORD in .env for ID-based OpenReview lookups."
        ),
        "retryable": False,
    }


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
    """GET at the v2 rate. Url-only: ``_get_client`` configures the client."""
    return await _throttle.get(_get_client(), url, **kwargs)


async def _throttled_v1_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at the slower v1 rate, then through the shared slot."""
    return await _v1_gap.get(_get_client(), url, **kwargs)


def pdf_path(canonical: str) -> Path:
    """Return the local cache path for an OpenReview paper PDF."""
    return stems.pdf_path(NAMESPACE, canonical)


async def _stream_pdf_from(
    api_version: ApiVersion, canonical: str, dest: Path
) -> tuple[dict[str, Any], bool]:
    """Stream a PDF from *api_version*'s ``/pdf?id=`` endpoint with bearer auth and 1x 401 retry.

    Returns ``(result, is_404)``.
    """
    token, err = await _get_token(api_version)
    if err is not None or token is None:
        return err or _missing_credentials_error(), False

    url = f"{_base_url(api_version)}/pdf?id={canonical}"
    not_found_msg = f"PDF not found on {LABEL} for: {canonical}"

    async def _attempt(bearer: str) -> dict[str, Any]:
        return await streaming.stream_to_file(
            _get_client(),
            url,
            dest,
            slot_factory=lambda: _throttle.slot(url),
            namespace=NAMESPACE,
            provider_label=LABEL,
            timeout=_PDF_TIMEOUT_SECONDS,
            not_found_message=not_found_msg,
            require_pdf=True,
            headers={"Authorization": f"Bearer {bearer}"},
        )

    result = await _attempt(token)
    if "error" in result and f"{LABEL} HTTP 401:" in str(result["error"]):
        _tokens.pop(api_version, None)
        new_token, relogin_err = await _get_token(api_version, force_refresh=True)
        if relogin_err is not None or new_token is None:
            return relogin_err or _missing_credentials_error(), False
        result = await _attempt(new_token)

    is_404 = result.get("error") == not_found_msg
    return result, is_404


async def download_pdf(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Download and cache an OpenReview PDF via authenticated API v2 → v1 fallback.

    Serves an already-cached PDF without requiring credentials. On a cache miss,
    requires ``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD``; missing or rejected
    credentials fail immediately without negative-caching.
    """
    canonical = extract_openreview_id(identifier)
    if canonical is None:
        return http.not_found(f"Not an {LABEL} ID: {identifier}")

    dest = pdf_path(canonical)
    extra = {"openreview_id": canonical, "pdf_url": PDF_URL.format(canonical)}

    if not force_refresh and (hit := artifact.cached_hit(dest)) is not None:
        return {**extra, **hit}

    # Validate credentials & v2 login before entering cached_download so auth
    # failures are never negative-cached against the paper.
    if not credentials_configured():
        return _missing_credentials_error()
    _, login_err = await _get_token("v2")
    if login_err is not None:
        return login_err

    async def _fetch() -> dict[str, Any]:
        res_v2, is_404 = await _stream_pdf_from("v2", canonical, dest)
        if not is_404:
            return res_v2
        res_v1, _ = await _stream_pdf_from("v1", canonical, dest)
        return res_v1

    return await protocol.cached_download(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity=_DOWNLOAD_NEG_ENTITY,
        canonical=canonical,
        dest=dest,
        fetch=_fetch,
        neg_ttl=_DOWNLOAD_NEG_TTL_SECONDS,
        force_refresh=force_refresh,
        extra_fields=extra,
        sf_key=("pdf", canonical),
    )


def _base_url(api_version: ApiVersion) -> str:
    return _V2_BASE_URL if api_version == "v2" else _V1_BASE_URL


def _auth_lock(api_version: ApiVersion) -> asyncio.Lock:
    lock = _auth_locks.get(api_version)
    if lock is None:
        lock = asyncio.Lock()
        _auth_locks[api_version] = lock
    return lock


async def _login(api_version: ApiVersion) -> tuple[str | None, dict[str, Any] | None]:
    """Authenticate via ``POST /login`` on *api_version* and cache the bearer token."""
    username = config.get("OPENREVIEW_USERNAME")
    password = config.get("OPENREVIEW_PASSWORD")
    if not username or not password:
        return None, _missing_credentials_error()

    url = f"{_base_url(api_version)}/login"
    try:
        response = await _get_client().post(url, json={"id": username, "password": password})
        if response.status_code in (400, 401, 403):
            return None, {
                "error": (
                    f"{LABEL}: login rejected (HTTP {response.status_code}). Check "
                    "OPENREVIEW_USERNAME and OPENREVIEW_PASSWORD (interactive MFA is "
                    "not supported)."
                ),
                "retryable": False,
            }
        response.raise_for_status()
        data = response.json()
    except http.JSON_PARSE_ERRORS:
        return None, http.parse_error_dict(LABEL)
    except http.HTTPX_ERRORS as exc:
        return None, http.error_dict(LABEL, exc)

    if not isinstance(data, dict):
        return None, http.parse_error_dict(LABEL)
    token = non_empty_str(data.get("token"))
    if token is None:
        return None, http.parse_error_dict(LABEL)

    raw_ttl = as_int(data.get("tokenExpiresIn"))
    ttl = (
        min(float(raw_ttl), _MAX_TOKEN_TTL_SECONDS)
        if raw_ttl is not None and raw_ttl > 0
        else _DEFAULT_TOKEN_TTL_SECONDS
    )
    expires_at = time.monotonic() + max(0.0, ttl - _TOKEN_REFRESH_MARGIN_SECONDS)
    _tokens[api_version] = _TokenEntry(token=token, expires_at=expires_at)
    return token, None


async def _get_token(
    api_version: ApiVersion, *, force_refresh: bool = False
) -> tuple[str | None, dict[str, Any] | None]:
    """Return a valid bearer token for *api_version*, logging in under a per-version lock."""
    now = time.monotonic()
    entry = _tokens.get(api_version)
    if not force_refresh and entry is not None and now < entry.expires_at:
        return entry.token, None

    async with _auth_lock(api_version):
        now = time.monotonic()
        entry = _tokens.get(api_version)
        if not force_refresh and entry is not None and now < entry.expires_at:
            return entry.token, None
        return await _login(api_version)


async def _authenticated_get(
    api_version: ApiVersion,
    path: str,
    *,
    params: dict[str, str | int],
) -> tuple[httpx.Response | None, dict[str, Any] | None]:
    """Send an authenticated GET, transparently re-logging in once on HTTP 401."""
    token, err = await _get_token(api_version)
    if err is not None or token is None:
        return None, err or _missing_credentials_error()

    url = f"{_base_url(api_version)}{path}"
    getter = _throttled_get if api_version == "v2" else _throttled_v1_get

    try:
        response = await getter(url, params=params, headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 401:
            _tokens.pop(api_version, None)
            new_token, relogin_err = await _get_token(api_version, force_refresh=True)
            if relogin_err is not None or new_token is None:
                return None, relogin_err or _missing_credentials_error()
            response = await getter(
                url, params=params, headers={"Authorization": f"Bearer {new_token}"}
            )
    except http.HTTPX_ERRORS as exc:
        return None, http.error_dict(LABEL, exc)
    return response, None


async def _fetch_note_from(
    api_version: ApiVersion, canonical: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch one note by ID from *api_version*.

    Returns ``(note, None)`` when found, ``(None, None)`` on a definitive miss
    (404 or empty ``notes`` list), or ``(None, error_dict)`` on auth/transport/parse failure.
    """
    response, err = await _authenticated_get(api_version, "/notes", params={"id": canonical})
    if err is not None or response is None:
        return None, err

    if response.status_code == 404:
        return None, None
    try:
        response.raise_for_status()
        data = response.json()
    except http.JSON_PARSE_ERRORS:
        return None, http.parse_error_dict(LABEL)
    except http.HTTPX_ERRORS as exc:
        return None, http.error_dict(LABEL, exc)

    parsed = parse_search_response(data)
    if parsed is None:
        return None, http.parse_error_dict(LABEL)

    notes = parsed["notes"]
    if not notes:
        return None, None
    return notes[0], None


async def get_note(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch one OpenReview note by ``openreview:<id>`` or forum/PDF URL (v2 → v1 fallback).

    Checks ``.cache/openreview/notes/`` first (7-day TTL; warmed by ``search_notes``).
    On a cache miss, requires ``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD``.
    Definitive misses across both v2 and v1 are negative-cached for 24h; credential
    and transient failures are never cached.
    """
    canonical = extract_openreview_id(identifier)
    if canonical is None:
        return http.not_found(f"{LABEL}: invalid identifier: {identifier!r}")

    async def _fetch() -> dict[str, Any]:
        if not credentials_configured():
            return _missing_credentials_error()

        for version in ("v2", "v1"):
            note, err = await _fetch_note_from(version, canonical)
            if err is not None:
                return err
            if note is not None:
                cache.put(NAMESPACE, "notes", canonical, note)
                return note

        not_found = http.not_found(f"{LABEL}: note not found: {canonical}")
        cache.put_negative(NAMESPACE, "notes", canonical, not_found)
        return not_found

    return await cache.cached_lookup(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity="notes",
        canonical=canonical,
        positive_ttl=_NOTE_TTL_SECONDS,
        fetch=_fetch,
        force_refresh=force_refresh,
    )


async def _fetch_forum_reviews_from(
    api_version: ApiVersion, canonical: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Fetch forum child notes from *api_version* and parse decision/reviews/counts."""
    response, err = await _authenticated_get(
        api_version,
        "/notes",
        params={"forum": canonical, "limit": _FORUM_NOTES_LIMIT},
    )
    if err is not None or response is None:
        return None, err

    if response.status_code == 404:
        return None, None
    try:
        response.raise_for_status()
        data = response.json()
    except http.JSON_PARSE_ERRORS:
        return None, http.parse_error_dict(LABEL)
    except http.HTTPX_ERRORS as exc:
        return None, http.error_dict(LABEL, exc)

    if not isinstance(data, dict) or not isinstance(data.get("notes"), list):
        return None, http.parse_error_dict(LABEL)
    raw_notes = data["notes"]
    if not raw_notes:
        return None, None

    parsed = parse_forum_reviews(raw_notes, canonical)
    if parsed is None:
        return None, http.parse_error_dict(LABEL)
    return parsed, None


async def get_forum_reviews(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch decision, meta-review, reviews, and thread counts for an OpenReview forum (v2 → v1).

    Requires ``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD`` on cache miss.
    Caches for 7 days under ``.cache/openreview/reviews/``; dual misses are
    negative-cached for 24h while credential and transient errors stay uncached.
    """
    canonical = extract_openreview_id(identifier)
    if canonical is None:
        return http.not_found(f"{LABEL}: invalid identifier: {identifier!r}")

    async def _fetch() -> dict[str, Any]:
        if not credentials_configured():
            return _missing_credentials_error()

        for version in ("v2", "v1"):
            parsed, err = await _fetch_forum_reviews_from(version, canonical)
            if err is not None:
                return err
            if parsed is not None:
                cache.put(NAMESPACE, "reviews", canonical, parsed)
                return parsed

        not_found = http.not_found(f"{LABEL}: forum not found: {canonical}")
        cache.put_negative(NAMESPACE, "reviews", canonical, not_found)
        return not_found

    return await cache.cached_lookup(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity="reviews",
        canonical=canonical,
        positive_ttl=_REVIEWS_TTL_SECONDS,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=("reviews", canonical),
    )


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
    base_url = _base_url(api_version)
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
