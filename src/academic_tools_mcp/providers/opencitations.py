"""OpenCitations client. Reference and citation edges for a DOI."""

from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import quote

import httpx

from ..net import clients, http
from ..net.throttle import Throttle
from ..store import singleflight
from ..util import config, doinorm, useragent
from ..util.jsonshape import coerce_int, dict_list, non_empty_str
from . import fetch

OPENCITATIONS_BASE_URL = "https://api.opencitations.net/index/v2"
NAMESPACE = "opencitations"

LABEL = "OpenCitations"


def _build_headers() -> dict[str, str]:
    """Build User-Agent headers plus optional ``OPENCITATIONS_ACCESS_TOKEN``."""
    headers = useragent.headers(config.get("OPENCITATIONS_MAILTO"))
    if token := config.get("OPENCITATIONS_ACCESS_TOKEN"):
        headers["authorization"] = token
    return headers


def _get_client() -> httpx.AsyncClient:
    """The pooled AsyncClient. Configured here or nowhere — see ``clients.get_client``."""
    return clients.get_client(NAMESPACE, headers=_build_headers(), timeout=30.0)


def _error_dict(exc: Exception) -> dict[str, Any]:
    """Build an error dict, adding a token-rejection hint on 403 when a token is configured."""
    result = http.error_dict(LABEL, exc)
    if (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code == 403
        and config.get("OPENCITATIONS_ACCESS_TOKEN")
    ):
        result.setdefault(
            "suggestion",
            "OpenCitations rejected the configured OPENCITATIONS_ACCESS_TOKEN. Unset it "
            "to fall back to unauthenticated access — the token buys no rate tier — or "
            "register a new one at https://opencitations.net/accesstoken.",
        )
    return result


_single_flight = singleflight.SingleFlight()

# Incoming citations accrue continuously; a week bounds how stale a count gets.
_POSITIVE_TTL_SECONDS = 7 * 86400.0


_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    # 180 req/min documented; concurrency 2 lets references and citations overlap.
    max_concurrent=2,
    min_gap_seconds=0.334,
    max_pending=5,
)


async def _throttled_get(url: str, **kwargs: Any) -> httpx.Response:
    """GET at OpenCitations' rate. Url-only: ``_get_client`` is the only place to configure it."""
    return await _throttle.get(_get_client(), url, **kwargs)


canonical_doi = doinorm.canonical


def _parse_ids(raw: Any) -> dict[str, str]:
    """Split OpenCitations' space-delimited ``prefix:value`` ID string into a dict."""
    text = non_empty_str(raw)
    if text is None:
        return {}
    ids: dict[str, str] = {}
    for token in text.split():
        prefix, sep, value = token.partition(":")
        # A token with no `:`, or with either half empty, is dropped: these flatten
        # onto the record, where a blank `doi` reads to an agent as a real identifier.
        if sep and prefix and value:
            ids[prefix] = value
    return ids


def _format_record(raw: dict[str, Any], id_field: str) -> dict[str, Any]:
    """Flatten one index record: ``id_field``'s IDs, ``creation``, the self-citation flags."""
    record: dict[str, Any] = _parse_ids(raw.get(id_field))
    record["creation"] = raw.get("creation")
    record["journal_self_citation"] = raw.get("journal_sc") == "yes"
    record["author_self_citation"] = raw.get("author_sc") == "yes"
    return record


def _edges_of(records: Any, *, kind: str, id_field: str) -> dict[str, Any] | None:
    """Format a raw index list as ``{kind: [...], count: N}``, or ``None`` if not a list."""
    if not isinstance(records, list):
        return None
    formatted = [_format_record(r, id_field) for r in dict_list(records)]
    return {kind: formatted, "count": len(formatted)}


def _count_of(records: Any) -> dict[str, Any] | None:
    """Parse ``[{"count": "N"}]`` into ``{"count": N}``, or ``None`` for a wrong shape."""
    if not isinstance(records, list) or not records or not isinstance(records[0], dict):
        return None
    count = coerce_int(records[0].get("count"))
    return {"count": count} if count is not None else None


async def _fetch_kind(
    doi: str,
    *,
    kind: str,
    noun: str,
    parse: Callable[[Any], dict[str, Any] | None],
    force_refresh: bool,
) -> dict[str, Any]:
    """Fetch one OpenCitations endpoint for a DOI, or return an error dict."""
    canonical = canonical_doi(doi)
    bare_doi = doinorm.normalize(doi)
    # safe="/" keeps the "doi:" prefix and the DOI's own slash literal.
    url = f"{OPENCITATIONS_BASE_URL}/{kind}/doi:{quote(bare_doi, safe='/')}"
    return await fetch.cached_json_get(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        label=LABEL,
        entity=kind,
        canonical=canonical,
        positive_ttl=_POSITIVE_TTL_SECONDS,
        fetch_response=lambda: _throttled_get(url),
        parse=parse,
        not_found_error=f"No {noun} found on OpenCitations for DOI: {doi}",
        url_guard=lambda: bool(bare_doi) and http.addresses_a_record(url),
        error_fn=_error_dict,
        force_refresh=force_refresh,
        sf_key=(kind, canonical),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def get_references(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch outgoing references for a DOI: ``{"references": [...], "count": N}``.

    Each record carries whatever IDs OpenCitations lists for the cited work (doi,
    omid, openalex, pmid), the ``creation`` date and the two self-citation flags.
    """
    return await _fetch_kind(
        doi,
        kind="references",
        noun="references",
        parse=partial(_edges_of, kind="references", id_field="cited"),
        force_refresh=force_refresh,
    )


async def get_citations(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch incoming citations for a DOI: ``{"citations": [...], "count": N}``.

    Same record shape as :func:`get_references`, for the works citing this DOI.
    """
    return await _fetch_kind(
        doi,
        kind="citations",
        noun="citations",
        parse=partial(_edges_of, kind="citations", id_field="citing"),
        force_refresh=force_refresh,
    )


async def get_reference_count(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch the outgoing-reference tally for a DOI: ``{"count": N}``."""
    return await _fetch_kind(
        doi,
        kind="reference-count",
        noun="reference count",
        parse=_count_of,
        force_refresh=force_refresh,
    )


async def get_citation_count(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Fetch the incoming-citation tally for a DOI: ``{"count": N}``."""
    return await _fetch_kind(
        doi,
        kind="citation-count",
        noun="citation count",
        parse=_count_of,
        force_refresh=force_refresh,
    )
