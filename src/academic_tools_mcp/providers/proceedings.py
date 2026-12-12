"""Shared HTML proceedings helpers for static conference sites (PMLR, NeurIPS)."""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any

import httpx

from ..download import streaming
from ..store import cache, singleflight
from ..util import textnorm

_META_RE = re.compile(
    r'<meta\s+name="(citation_[^"]+)"\s+content="([^"]*)"',
    re.IGNORECASE,
)


def parse_citation_metas(page_html: str) -> dict[str, list[str]]:
    """Extract lowercase ``citation_*`` ``<meta>`` tag values from an HTML page."""
    metas: dict[str, list[str]] = {}
    for match in _META_RE.finditer(page_html):
        key = match.group(1).lower()
        val = html.unescape(match.group(2)).strip()
        if val:
            metas.setdefault(key, []).append(val)
    return metas


def first_meta(metas: dict[str, list[str]], key: str) -> str | None:
    """Return the first value for ``key`` in ``metas``, or ``None``."""
    values = metas.get(key)
    return values[0] if values else None


def page_range(metas: dict[str, list[str]]) -> str | None:
    """Combine ``citation_firstpage`` and ``citation_lastpage`` into ``'first-last'``."""
    first = first_meta(metas, "citation_firstpage")
    last = first_meta(metas, "citation_lastpage")
    return f"{first}-{last}" if first and last else first


def filter_papers_by_query(papers: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Filter cached proceedings paper dicts whose title+authors contain every folded token."""
    tokens = textnorm.fold_alnum(query).split()
    return [
        entry
        for entry in papers
        if all(
            tok
            in textnorm.fold_alnum(f"{entry.get('title', '')} {' '.join(entry.get('authors', []))}")
            for tok in tokens
        )
    ]


async def download_proceedings_pdf(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    label: str,
    canonical: str,
    id_field: str,
    default_url: str,
    client_factory: Callable[[], httpx.AsyncClient],
    slot_factory: Callable[[str], Any],
    timeout: float,  # noqa: ASYNC109 — httpx's own timeout, not a cancel scope
    neg_ttl: float,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Download a proceedings PDF, preferring a cached paper's ``pdf_url`` over ``default_url``."""

    async def _resolve_url() -> str:
        cached_paper = cache.get(namespace, "papers", canonical, count=False)
        if isinstance(cached_paper, dict):
            url = cached_paper.get("pdf_url")
            if isinstance(url, str) and url:
                return url
        return default_url

    return await streaming.cached_pdf_download(
        single_flight=single_flight,
        namespace=namespace,
        provider_label=label,
        entity="downloads",
        canonical=canonical,
        resolve_url=_resolve_url,
        client_factory=client_factory,
        slot_factory=slot_factory,
        timeout=timeout,
        neg_ttl=neg_ttl,
        not_found_message=f"PDF not found on {label} for: {canonical}",
        force_refresh=force_refresh,
        extra_fields={id_field: canonical},
        sf_key=("pdf", canonical),
    )
