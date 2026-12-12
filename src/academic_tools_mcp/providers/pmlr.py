"""PMLR (``proceedings.mlr.press``) client: ICML, AISTATS, COLT, CoRL, CHIL proceedings.

Static HTML pages with clean ``citation_*`` meta tags, verbatim BibTeX blocks,
and open-access PDFs. Published volumes are immutable, so volume indexes and
paper pages cache for 30 days (1 HTTP hit per volume for any number of searches).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from ..net import clients, http
from ..net.throttle import Throttle
from ..store import singleflight, stems
from ..util import useragent
from . import fetch, proceedings
from .pmlr_parse import (
    BASE_URL,
    PAPER_URL,
    VENUE_ALIASES,
    canonical_key,
    default_pdf_url,
    extract_pmlr_id,
    is_pmlr_id,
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
    return await fetch.cached_text_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity="papers",
        canonical=canonical,
        positive_ttl=_PAPER_TTL_SECONDS,
        url_guard=lambda: http.addresses_a_record(url),
        fetch_response=lambda: _throttled_get(url),
        parse=lambda text: parse_paper_page(text, canonical),
        not_found_error=f"{LABEL}: paper not found: {canonical}",
        force_refresh=force_refresh,
        sf_key=("paper", canonical),
    )


async def list_volumes(*, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache the PMLR volume catalog from ``proceedings.mlr.press/``."""
    return await fetch.cached_text_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity="catalog",
        canonical="volumes",
        positive_ttl=_CATALOG_TTL_SECONDS,
        fetch_response=lambda: _throttled_get(f"{BASE_URL}/"),
        parse=lambda text: {"volumes": vols} if (vols := parse_volume_catalog(text)) else None,
        not_found_error=f"{LABEL}: volume catalog not found",
        force_refresh=force_refresh,
        sf_key=("catalog", "volumes"),
    )


async def _get_volume_papers(volume: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache all paper entries for a single PMLR volume (e.g. ``'v235'``)."""
    url = f"{BASE_URL}/{volume}/"
    return await fetch.cached_text_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity="volumes",
        canonical=volume,
        positive_ttl=_VOLUME_TTL_SECONDS,
        fetch_response=lambda: _throttled_get(url),
        parse=lambda text: (
            {"volume": volume, "papers": items} if (items := parse_volume_papers(text)) else None
        ),
        not_found_error=f"{LABEL}: volume not found: {volume}",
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

    matches = proceedings.filter_papers_by_query(vol_data.get("papers", []), query)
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
    return await proceedings.download_proceedings_pdf(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        canonical=canonical,
        id_field="pmlr_id",
        default_url=default_pdf_url(canonical),
        client_factory=_get_client,
        slot_factory=_throttle.slot,
        timeout=_PDF_TIMEOUT_SECONDS,
        neg_ttl=_DOWNLOAD_NEG_TTL_SECONDS,
        force_refresh=force_refresh,
    )
