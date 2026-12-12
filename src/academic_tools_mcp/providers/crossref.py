"""Crossref client. Title search and metadata, with a tighter pace for search."""

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

from ..net import clients, http
from ..net.throttle import SubGap, Throttle
from ..store import cache, singleflight
from ..util import config, doinorm, useragent
from ..util.jsonshape import dict_list_field, non_empty_str, str_or_none as _str_or_none
from . import fetch
from .crossref_parse import (
    _message_of,
    abstract_text as abstract_text,
    author_name as author_name,
    canonical_doi,
    institution_name as institution_name,
    relations as relations,
    retracts as retracts,
    updates as updates,
    work_date as work_date,
)

CROSSREF_BASE_URL = "https://api.crossref.org/v1"
NAMESPACE = "crossref"

LABEL = "Crossref"

# A ceiling `_observe_pool` promotes to, never a starting point: the rate we take
# must follow the identity Crossref *confirms* it received.
_POLITE_MAX_CONCURRENT = 3
_POLITE_REQUEST_GAP = 0.1  # 100ms -> 10 req/sec
_POLITE_SEARCH_GAP = 0.334  # ~3 req/sec

_PUBLIC_MAX_CONCURRENT = 1
_PUBLIC_REQUEST_GAP = 0.2  # 200ms -> 5 req/sec
_PUBLIC_SEARCH_GAP = 1.0  # 1 req/sec

_MAX_PENDING = 5

# Our own ceiling on a triage list, not Crossref's (it allows 1000).
MAX_SEARCH_ROWS = 20


def in_polite_pool() -> bool:
    """Return True if a valid ``CROSSREF_MAILTO`` address is configured."""
    return useragent.normalize_mailto(config.get("CROSSREF_MAILTO")) is not None


_single_flight = singleflight.SingleFlight()

# Same span as OpenAlex works: a reference list grows as publishers re-deposit.
_POSITIVE_TTL_SECONDS = 30 * 86400.0


def _build_headers() -> dict[str, str]:
    """Build request headers with User-Agent (and ``mailto`` when configured)."""
    return useragent.headers(config.get("CROSSREF_MAILTO"))


def _build_params() -> dict[str, str]:
    """Return scrubbed ``mailto`` query param when configured, else ``{}``.

    Crossref meters the polite pool by query address, not just User-Agent.
    """
    contact = useragent.normalize_mailto(config.get("CROSSREF_MAILTO"))
    return {"mailto": contact} if contact else {}


def _get_client() -> httpx.AsyncClient:
    """The pooled AsyncClient. Configured here or nowhere — see ``clients.get_client``."""
    return clients.get_client(NAMESPACE, headers=_build_headers(), timeout=30.0)


# Public whatever the config says; a Semaphore cannot shed permits, so starting wide
# would be unrecoverable.
_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    max_concurrent=_PUBLIC_MAX_CONCURRENT,
    min_gap_seconds=_PUBLIC_REQUEST_GAP,
    max_pending=_MAX_PENDING,
)


def in_confirmed_polite_pool() -> bool:
    """Whether Crossref has confirmed the polite pool served us, and we took its rate."""
    return _throttle.max_concurrent == _POLITE_MAX_CONCURRENT


def _observe_pool(response: httpx.Response) -> None:
    """Promote to the polite rate tier once Crossref's ``x-api-pool`` confirms ``polite-*``."""
    if not in_polite_pool():
        return
    pool = response.headers.get("x-api-pool", "").strip().lower()
    if pool.split("-", 1)[0] != "polite":
        return
    _throttle.widen(max_concurrent=_POLITE_MAX_CONCURRENT, min_gap_seconds=_POLITE_REQUEST_GAP)
    _search_gap.widen(min_gap_seconds=_POLITE_SEARCH_GAP)


async def _throttled_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at Crossref's rate. Url-only: ``_get_client`` is the only place to configure it."""
    response = await _throttle.get(_get_client(), url, **kwargs)
    _observe_pool(response)
    return response


_search_gap = SubGap(_throttle, min_gap_seconds=_PUBLIC_SEARCH_GAP)


def reset_pool_tier() -> None:
    """Reset throttle limits back to the public tier (test seam)."""
    _throttle.max_concurrent = _PUBLIC_MAX_CONCURRENT
    _throttle.min_gap_seconds = _PUBLIC_REQUEST_GAP
    _search_gap.min_gap_seconds = _PUBLIC_SEARCH_GAP
    _throttle.reset()


async def _throttled_search_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at Crossref's tighter *search* rate, then through the singles slot."""
    await _search_gap.wait()
    return await _throttled_get(url, **kwargs)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def search_works(
    bibliographic: str,
    year: int | None = None,
    rows: int = 5,
) -> dict[str, Any]:
    """Search Crossref works by bibliographic query (title, author, etc.).

    Returns ``{"items": [...], "total_results": N | None}`` — dict-shaped hits only, and
    Crossref omits its count on some responses — or ``{"error": ...}`` on transport/HTTP
    failure or a wrong-shape body. The list is not cached (ad-hoc queries), but each hit
    with a DOI warms the works cache.
    """
    params = _build_params()
    params["query.bibliographic"] = bibliographic
    params["rows"] = str(min(max(rows, 1), MAX_SEARCH_ROWS))
    if year is not None:
        # Year-only on purpose: a fully-specified date drops works whose deposited date
        # is itself year-only (CrossRef/rest-api-doc#7).
        params["filter"] = f"from-pub-date:{year},until-pub-date:{year}"

    data, err = await fetch.json_get(
        lambda: _throttled_search_get(f"{CROSSREF_BASE_URL}/works", params=params),
        label=LABEL,
    )
    if err is not None:
        return err

    # Reject missing/malformed ``message`` or ``items`` as parse errors rather than empty results.
    message = _message_of(data)
    if message is None:
        return http.parse_error_dict(LABEL)

    items = dict_list_field(message, "items")
    if items is None:
        return http.parse_error_dict(LABEL)

    # A hit has the same shape as /works/{doi}, so a later get_work — the graph tools and
    # paper.py's fallback_crossref, never get_paper_metadata's main path — is free.
    for item in items:
        doi = non_empty_str(item.get("DOI"))
        if doi is None:
            continue
        cache.warm(
            NAMESPACE, "works", canonical_doi(doi), item, max_age_seconds=_POSITIVE_TTL_SECONDS
        )

    return {"items": items, "total_results": message.get("total-results")}


async def _fetch_doi_entity(
    doi: str,
    *,
    entity: str,
    suffix: str = "",
    extract: Callable[[Any], dict[str, Any] | None],
    bad_id_message: str,
    on_404: Callable[[], Awaitable[str]] | None = None,
    force_refresh: bool,
    sf_key: Any = None,
) -> dict[str, Any]:
    """Fetch one DOI-keyed Crossref entity (``/works/{doi}`` or ``/works/{doi}/agency``)."""
    canonical = canonical_doi(doi)
    bare_doi = doinorm.normalize(doi)
    # Percent-encoded so a reserved character can't truncate the request to the
    # wrong record; the DOI's own slash stays literal.
    work_url = f"{CROSSREF_BASE_URL}/works/{quote(bare_doi, safe='/')}"
    return await fetch.cached_json_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity=entity,
        canonical=canonical,
        positive_ttl=_POSITIVE_TTL_SECONDS,
        fetch_response=lambda: _throttled_get(f"{work_url}{suffix}", params=_build_params()),
        parse=extract,
        not_found_error=bad_id_message,
        # Checked on `work_url` before `suffix` so `.`/`..` in the DOI is caught.
        url_guard=lambda: http.addresses_a_record(work_url),
        on_404=on_404,
        force_refresh=force_refresh,
        sf_key=sf_key,
    )


def _agency_of(data: Any) -> dict[str, Any] | None:
    """The ``message.agency`` dict from a Crossref ``/agency`` response, or ``None``."""
    message = _message_of(data)
    agency = message.get("agency") if message is not None else None
    return agency if isinstance(agency, dict) else None


async def get_agency(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch the registration agency for ``doi`` (e.g. ``crossref``, ``datacite``)."""
    return await _fetch_doi_entity(
        doi,
        entity="agency",
        suffix="/agency",
        extract=_agency_of,
        bad_id_message=f"No agency found on Crossref for DOI: {doi}",
        force_refresh=force_refresh,
        # Explicit: `get_work` calls this from inside its own slot under the bare DOI,
        # and a shared key would await the future it is itself leading.
        sf_key=("agency", canonical_doi(doi)),
    )


async def _agency_label(doi: str) -> str | None:
    """Best-effort non-Crossref registrar name for ``doi``, or ``None``."""
    agency = await get_agency(doi)
    if "error" in agency:
        return None
    label = _str_or_none(agency.get("label")) or _str_or_none(agency.get("id"))
    return None if label and label.strip().lower() == "crossref" else label


async def get_work(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch a Crossref work's ``message`` object by DOI, using cache when available."""
    base_not_found = f"No work found on Crossref for DOI: {doi}"

    async def _work_not_found() -> str:
        # The agency turns "we don't have it" into "nobody here ever will" for a
        # DataCite DOI, and rides the same negative entry, so it is paid once per DOI.
        agency = await _agency_label(doi)
        if agency is None:
            return base_not_found
        return f"{base_not_found}. It is registered with {agency}, which this server does not index"

    return await _fetch_doi_entity(
        doi,
        entity="works",
        extract=_message_of,
        bad_id_message=base_not_found,
        on_404=_work_not_found,
        force_refresh=force_refresh,
    )
