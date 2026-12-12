"""NeurIPS proceedings client (``proceedings.neurips.cc``): zero-auth metadata, BibTeX, PDFs.

Annual proceedings indexes and paper pages are static once published, so both
cache for 30 days (1 HTTP hit per year for any number of local title/author searches).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from ..net import clients, http
from ..net.throttle import Throttle
from ..store import cache, singleflight, stems
from ..util import useragent
from . import fetch, proceedings
from .neurips_parse import (
    ABSTRACT_URL_TEMPLATES,
    BASE_URL,
    BIBTEX_URL,
    DEFAULT_PDF_URL,
    YEAR_INDEX_URL,
    canonical_key,
    extract_neurips_id,
    is_neurips_id,
    parse_paper_page,
    parse_year_index,
)

__all__ = [
    "BASE_URL",
    "LABEL",
    "MAX_SEARCH_RESULTS",
    "MIN_YEAR",
    "NAMESPACE",
    "canonical_key",
    "download_pdf",
    "extract_neurips_id",
    "get_paper",
    "is_neurips_id",
    "parse_paper_page",
    "parse_year_index",
    "pdf_path",
    "search_papers",
]

NAMESPACE = "neurips"
LABEL = "NeurIPS"
MAX_SEARCH_RESULTS = 25
MIN_YEAR = 1987

_PAPER_TTL_SECONDS = 30 * 86400.0
_YEAR_TTL_SECONDS = 30 * 86400.0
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
    """GET through the NeurIPS throttle. Url-only: ``_get_client`` configures the client."""
    return await _throttle.get(_get_client(), url, **kwargs)


def pdf_path(canonical: str) -> Path:
    """Return the local cache path for a NeurIPS paper PDF."""
    return stems.pdf_path(NAMESPACE, canonical)


async def _fetch_bibtex(year: str, paper_hash: str) -> str | None:
    """Best-effort fetch of NeurIPS's verbatim ``-Bibtex.bib`` file."""
    url = BIBTEX_URL.format(year=year, hash=paper_hash)
    try:
        resp = await _throttled_get(url)
        if resp.status_code == 200 and "@inproceedings" in resp.text.lower():
            return resp.text
    except http.HTTPX_ERRORS:
        return None
    return None


async def get_paper(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and parse one NeurIPS paper page + verbatim BibTeX by ``neurips:<year>/<hash>`` or URL."""
    canonical = extract_neurips_id(identifier)
    if canonical is None:
        return http.not_found(f"{LABEL}: invalid identifier: {identifier!r}")

    year_str, paper_hash = canonical.split("/", 1)

    async def _fetch() -> dict[str, Any]:
        candidate_urls = [
            tmpl.format(year=year_str, hash=paper_hash) for tmpl in ABSTRACT_URL_TEMPLATES
        ]
        if identifier.strip().lower().startswith(
            ("http://", "https://")
        ) and identifier.strip().endswith(".html"):
            candidate_urls = [identifier.strip(), *candidate_urls]

        page_html: str | None = None
        matched_url: str | None = None
        for url in candidate_urls:
            try:
                response = await _throttled_get(url)
                if response.status_code == 404:
                    continue
                response.raise_for_status()
                page_html = response.text
                matched_url = url
                break
            except http.HTTPX_ERRORS as exc:
                return http.error_dict(LABEL, exc)

        if page_html is None or matched_url is None:
            err = http.not_found(f"{LABEL}: paper not found: {canonical}")
            cache.put_negative(NAMESPACE, "papers", canonical, err)
            return err

        bib = await _fetch_bibtex(year_str, paper_hash)
        parsed = parse_paper_page(page_html, canonical, page_url=matched_url, bibtex=bib)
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


async def _get_year_papers(year: int, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch and cache all paper listings for one NeurIPS conference year."""
    url = YEAR_INDEX_URL.format(year=year)
    key = str(year)
    return await fetch.cached_text_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity="years",
        canonical=key,
        positive_ttl=_YEAR_TTL_SECONDS,
        fetch_response=lambda: _throttled_get(url),
        parse=lambda text: (
            {"year": year, "papers": items} if (items := parse_year_index(text)) else None
        ),
        not_found_error=f"{LABEL}: proceedings year not found: {year}",
        force_refresh=force_refresh,
        sf_key=("year", key),
    )


async def search_papers(
    query: str,
    *,
    year: int,
    limit: int = 10,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Search papers in a NeurIPS proceedings year index (cached 30 days)."""
    clamped_limit = max(1, min(limit, MAX_SEARCH_RESULTS))
    year_data = await _get_year_papers(year, force_refresh=force_refresh)
    if "error" in year_data:
        return year_data

    matches = proceedings.filter_papers_by_query(year_data.get("papers", []), query)
    return {
        "year": year,
        "total_results": len(matches),
        "papers": matches[:clamped_limit],
    }


async def download_pdf(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Download and cache a NeurIPS camera-ready PDF into ``.cache/neurips/pdfs/``."""
    canonical = extract_neurips_id(identifier)
    if canonical is None:
        return http.not_found(f"Not a {LABEL} ID: {identifier}")

    year_str, paper_hash = canonical.split("/", 1)
    return await proceedings.download_proceedings_pdf(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        canonical=canonical,
        id_field="neurips_id",
        default_url=DEFAULT_PDF_URL.format(year=year_str, hash=paper_hash),
        client_factory=_get_client,
        slot_factory=_throttle.slot,
        timeout=_PDF_TIMEOUT_SECONDS,
        neg_ttl=_DOWNLOAD_NEG_TTL_SECONDS,
        force_refresh=force_refresh,
    )
