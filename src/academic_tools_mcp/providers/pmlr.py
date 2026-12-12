"""PMLR (``proceedings.mlr.press``) client: ICML, AISTATS, COLT, CoRL, CHIL proceedings.

Static HTML pages with clean ``citation_*`` meta tags, verbatim BibTeX blocks,
and open-access PDFs. Published volumes are immutable, so volume indexes and
paper pages cache for 30 days (1 HTTP hit per volume for any number of searches).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from ..download import streaming
from ..net import clients, http
from ..net.throttle import Throttle
from ..store import cache, singleflight, stems
from ..util import useragent
from .pmlr_parse import (
    BASE_URL,
    PAPER_URL,
    VENUE_ALIASES,
    canonical_key,
    default_pdf_url,
    extract_pmlr_id,
    is_pmlr_id,
    norm_match_text,
    normalize_volume,
    parse_paper_page,
    parse_volume_catalog,
    parse_volume_papers,
)

__all__ = [
    "BASE_URL",
    "LABEL",
    "MAX_SEARCH_RESULTS",
    "NAMESPACE",
    "PAPER_URL",
    "canonical_key",
    "default_pdf_url",
    "download_pdf",
    "extract_pmlr_id",
    "get_paper",
    "is_pmlr_id",
    "list_volumes",
    "parse_paper_page",
    "parse_volume_catalog",
    "parse_volume_papers",
    "pdf_path",
    "search_papers",
]

NAMESPACE = "pmlr"
LABEL = "PMLR"
MAX_SEARCH_RESULTS = 25

_PAPER_TTL_SECONDS = 30 * 86400.0
_VOLUME_TTL_SECONDS = 30 * 86400.0
_CATALOG_TTL_SECONDS = 7 * 86400.0
_DOWNLOAD_NEG_ENTITY = "downloads"
_DOWNLOAD_NEG_TTL_SECONDS = 86400.0
_PDF_TIMEOUT_SECONDS = 60.0


def _get_client() -> httpx.AsyncClient:
    """The pooled AsyncClient. Configured here or nowhere — see ``clients.get_client``."""
    return clients.get_client(NAMESPACE, headers=useragent.headers(), timeout=30.0)


_single_flight = singleflight.SingleFlight()

_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    max_concurrent=2,
    min_gap_seconds=0.5,
    max_pending=5,
)


async def _throttled_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET through the PMLR throttle. Url-only: ``_get_client`` configures the client."""
    return await _throttle.get(_get_client(), url, **kwargs)


def pdf_path(canonical: str) -> Path:
    """Return the local cache path for a PMLR paper PDF."""
    return stems.pdf_path(NAMESPACE, canonical)


async def get_paper(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and parse one PMLR paper page by ``pmlr:v<N>/<slug>`` or URL."""
    canonical = extract_pmlr_id(identifier)
    if canonical is None:
        return http.not_found(f"{LABEL}: invalid identifier: {identifier!r}")

    url = PAPER_URL.format(canonical)

    async def _fetch() -> dict[str, Any]:
        if not http.addresses_a_record(url):
            return http.not_found(f"{LABEL}: invalid identifier: {identifier!r}")
        try:
            response = await _throttled_get(url)
            if response.status_code == 404:
                err = http.not_found(f"{LABEL}: paper not found: {canonical}")
                cache.put_negative(NAMESPACE, "papers", canonical, err)
                return err
            response.raise_for_status()
            parsed = parse_paper_page(response.text, canonical)
        except http.HTTPX_ERRORS as exc:
            return http.error_dict(LABEL, exc)

        if parsed is None:
            return http.parse_error_dict(LABEL)
        cache.put(NAMESPACE, "papers", canonical, parsed)
        return parsed

    return await cache.cached_lookup(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity="papers",
        canonical=canonical,
        positive_ttl=_PAPER_TTL_SECONDS,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=("paper", canonical),
    )


async def list_volumes(*, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache the PMLR volume catalog from ``proceedings.mlr.press/``."""

    async def _fetch() -> dict[str, Any]:
        try:
            response = await _throttled_get(f"{BASE_URL}/")
            response.raise_for_status()
            volumes = parse_volume_catalog(response.text)
        except http.HTTPX_ERRORS as exc:
            return http.error_dict(LABEL, exc)
        if not volumes:
            return http.parse_error_dict(LABEL)
        record = {"volumes": volumes}
        cache.put(NAMESPACE, "catalog", "volumes", record)
        return record

    return await cache.cached_lookup(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity="catalog",
        canonical="volumes",
        positive_ttl=_CATALOG_TTL_SECONDS,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=("catalog", "volumes"),
    )


async def _get_volume_papers(volume: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache all paper entries for a single PMLR volume (e.g. ``'v235'``)."""
    url = f"{BASE_URL}/{volume}/"

    async def _fetch() -> dict[str, Any]:
        try:
            response = await _throttled_get(url)
            if response.status_code == 404:
                err = http.not_found(f"{LABEL}: volume not found: {volume}")
                cache.put_negative(NAMESPACE, "volumes", volume, err)
                return err
            response.raise_for_status()
            papers_list = parse_volume_papers(response.text)
        except http.HTTPX_ERRORS as exc:
            return http.error_dict(LABEL, exc)
        if not papers_list:
            return http.parse_error_dict(LABEL)
        record = {"volume": volume, "papers": papers_list}
        cache.put(NAMESPACE, "volumes", volume, record)
        return record

    return await cache.cached_lookup(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity="volumes",
        canonical=volume,
        positive_ttl=_VOLUME_TTL_SECONDS,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=("volume", volume),
    )


def _match_volumes(
    catalog: list[dict[str, Any]], *, venue: str | None, year: int | None
) -> list[dict[str, Any]]:
    needles: tuple[str, ...] = ()
    if venue:
        raw = venue.strip().lower()
        alias = VENUE_ALIASES.get(raw)
        needles = (raw, alias) if alias else (raw,)
    matched = []
    for vol in catalog:
        if year is not None and vol.get("year") != year:
            continue
        title_low = str(vol.get("title", "")).lower()
        if needles and not any(n in title_low for n in needles):
            continue
        matched.append(vol)
    return matched


async def search_papers(
    query: str,
    *,
    volume: str | None = None,
    venue: str | None = None,
    year: int | None = None,
    limit: int = 10,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Search papers inside a PMLR volume (by explicit ``volume`` or ``venue`` + ``year``)."""
    clamped_limit = max(1, min(limit, MAX_SEARCH_RESULTS))
    target_vol: str | None = None

    if volume is not None:
        target_vol = normalize_volume(volume)
        if target_vol is None:
            return http.not_found(f"{LABEL}: invalid volume: {volume!r} (expected e.g. 'v235').")
    else:
        cat = await list_volumes(force_refresh=force_refresh)
        if "error" in cat:
            return cat
        candidates = _match_volumes(cat.get("volumes", []), venue=venue, year=year)
        if not candidates:
            return {
                "error": f"{LABEL}: no volume matched venue={venue!r}, year={year!r}.",
                "retryable": False,
            }
        if len(candidates) > 1:
            return {
                "error": (
                    f"{LABEL}: {len(candidates)} volumes matched; pass `volume` explicitly "
                    "(e.g. " + ", ".join(c["volume"] for c in candidates[:5]) + ")."
                ),
                "retryable": False,
                "matching_volumes": candidates[:10],
            }
        target_vol = candidates[0]["volume"]

    vol_data = await _get_volume_papers(target_vol, force_refresh=force_refresh)
    if "error" in vol_data:
        return vol_data

    tokens = norm_match_text(query).split()
    all_papers = vol_data.get("papers", [])
    matches: list[dict[str, Any]] = []
    for entry in all_papers:
        haystack = norm_match_text(f"{entry.get('title', '')} {' '.join(entry.get('authors', []))}")
        if all(tok in haystack for tok in tokens):
            matches.append(entry)

    return {
        "volume": target_vol,
        "total_results": len(matches),
        "papers": matches[:clamped_limit],
    }


async def download_pdf(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Download and cache a PMLR paper PDF into ``.cache/pmlr/pdfs/``."""
    canonical = extract_pmlr_id(identifier)
    if canonical is None:
        return http.not_found(f"Not a {LABEL} ID: {identifier}")

    async def _resolve_url() -> str:
        cached_paper = cache.get(NAMESPACE, "papers", canonical, count=False)
        if isinstance(cached_paper, dict):
            url = cached_paper.get("pdf_url")
            if isinstance(url, str) and url:
                return url
        return default_pdf_url(canonical)

    return await streaming.cached_pdf_download(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        provider_label=LABEL,
        entity=_DOWNLOAD_NEG_ENTITY,
        canonical=canonical,
        resolve_url=_resolve_url,
        client_factory=_get_client,
        slot_factory=_throttle.slot,
        timeout=_PDF_TIMEOUT_SECONDS,
        neg_ttl=_DOWNLOAD_NEG_TTL_SECONDS,
        not_found_message=f"PDF not found on {LABEL} for: {canonical}",
        force_refresh=force_refresh,
        extra_fields={"pmlr_id": canonical},
        sf_key=("pdf", canonical),
    )
