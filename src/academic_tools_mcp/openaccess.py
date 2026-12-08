"""Open-access PDF download path for generic publisher DOIs and OpenAlex works.

arxiv/biorxiv/acl derive a PDF URL from the identifier; a generic publisher DOI
or DOI-less OpenAlex work ID has none, but OpenAlex often surfaces one. The gate
is on *resolution*: the only URL this module will fetch is the one OpenAlex
reports, never a caller-supplied one — a metadata-gated fetcher, not a general
scraper.

The gate also checks every host on the path: ``best_pdf_url`` and every
redirect hop in ``stream_to_file`` must pass ``http.is_public_http_url``,
rejecting non-HTTP(S) schemes and loopback, RFC 1918 private, link-local /
cloud-metadata, or reserved addresses before a request is sent.
"""

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

import httpx

from . import imports, routing
from .download import protocol, streaming
from .net import clients
from .net.throttle import Throttle
from .providers import openalex
from .store import singleflight
from .util import jsonshape, useragent

NAMESPACE = "oa_download"

# Agent-facing provider name; it prefixes every error this module returns.
LABEL = "OA download"

# The slot is held for the whole stream, so this caps concurrent downloads, not requests.
_MAX_CONCURRENT = 2

# The gap alone is per host (per_host=True below): one journal's DOIs all hit one domain.
_MIN_REQUEST_GAP = 1.0
_MAX_PENDING = 5

_single_flight = singleflight.SingleFlight()

_PDF_TIMEOUT_SECONDS = 60.0

_NEG_ENTITY = "downloads"
# Long enough to stop a retrying agent's churn, short against how often OA status flips.
_NEG_TTL_SECONDS = 24 * 60 * 60


def _get_client() -> httpx.AsyncClient:
    """The pooled AsyncClient. Configured here or nowhere — see ``clients.get_client``.

    Download-only, so ``_PDF_TIMEOUT_SECONDS`` is what gets baked in; arxiv/biorxiv
    bake in a metadata timeout and widen it per PDF call. ``follow_redirects`` is the
    default anyway, stated because this path's URL comes from upstream data.
    """
    return clients.get_client(
        NAMESPACE,
        headers=useragent.headers(),
        timeout=_PDF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )


_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    max_concurrent=_MAX_CONCURRENT,
    min_gap_seconds=_MIN_REQUEST_GAP,
    max_pending=_MAX_PENDING,
    per_host=True,
)


def _request_slot(url: str) -> AbstractAsyncContextManager[None]:
    """Rate-limit slot for one OA fetch (``Throttle.slot``); the test seam."""
    return _throttle.slot(url)


async def _resolve_and_download(
    identifier: str, dest: Path, *, force_refresh: bool
) -> dict[str, Any]:
    """Resolve the OA PDF URL via OpenAlex and stream it to ``dest``.

    Returns the raw result dict; ``cached_download`` owns the negative-cache decision.
    """
    work = await openalex.get_work(identifier, force_refresh=force_refresh)
    if "error" in work:
        # Prefixed, flags untouched: the agent called download_pdf, not OpenAlex.
        relabelled = {**work, "error": f"{LABEL}: {work['error']}"}
        # Allowlist: a non-retryable 4xx arrives unflagged, so unknown != definitive.
        if work.get("not_found") is True or work.get("retryable") is False:
            return {**relabelled, "suggestion": imports.IMPORT_SUGGESTION}
        return relabelled

    url = openalex.best_pdf_url(work)
    if not url:
        oa_status = jsonshape.as_dict(work.get("open_access")).get("oa_status")
        return {
            "error": (
                f"No open-access PDF URL available for {identifier!r} "
                f"(oa_status={oa_status!r}). The paper may be "
                "closed-access, or OpenAlex only knows a landing page."
            ),
            "retryable": False,
            "suggestion": imports.IMPORT_SUGGESTION,
        }

    client = _get_client()
    result = await streaming.stream_to_file(
        client,
        url,
        dest,
        # Keyed pre-redirect: the slot predates the response, so a chase is paced
        # under the first host's netloc.
        slot_factory=lambda: _request_slot(url),
        namespace=NAMESPACE,
        provider_label=LABEL,
        timeout=_PDF_TIMEOUT_SECONDS,
        require_pdf=True,
        not_found_message=(f"Open-access PDF not found at {url} for {identifier}"),
    )
    # Same hatch for a 404 or a non-PDF; the predicate excludes a cap abort and a 0-byte blip.
    if protocol.is_definitive_failure(result):
        return {**result, "suggestion": imports.IMPORT_SUGGESTION}
    return result


async def download_pdf(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Download a generic-DOI PDF via its OpenAlex open-access URL.

    Streams ``openalex.best_pdf_url`` into the ``manual`` namespace, where the rest
    of the pipeline finds it. Returns ``{path, size_bytes, cached}`` or ``{error,
    retryable?, suggestion?}``; failures *this module* establishes are negative-cached
    for ``_NEG_TTL_SECONDS``, while a DOI OpenAlex doesn't know rides OpenAlex's own
    entry. Concurrent callers for one identifier share a fetch.
    """
    target = routing.resolve_target(identifier)
    dest = target["pdf_path"]

    async def _fetch() -> dict[str, Any]:
        return await _resolve_and_download(identifier, dest, force_refresh=force_refresh)

    # force_refresh does two jobs: _fetch re-resolves OpenAlex, cached_download re-streams.
    return await protocol.cached_download(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        entity=_NEG_ENTITY,
        canonical=target["canonical"],
        dest=dest,
        fetch=_fetch,
        neg_ttl=_NEG_TTL_SECONDS,
        force_refresh=force_refresh,
    )
