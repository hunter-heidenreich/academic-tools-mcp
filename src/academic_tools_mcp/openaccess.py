"""Open-access PDF download path for generic publisher DOIs and OpenAlex works.

Fetches only the OA PDF URL reported by OpenAlex (never caller-supplied URLs),
with every host and redirect hop validated by ``http.is_public_http_url``.
"""

from typing import Any

import httpx

from . import imports, routing
from .download import streaming
from .net import clients
from .net.throttle import Throttle
from .providers import openalex
from .store import singleflight
from .util import jsonshape, useragent

NAMESPACE = "oa_download"
LABEL = "OA download"

_single_flight = singleflight.SingleFlight()

_PDF_TIMEOUT_SECONDS = 60.0

_NEG_ENTITY = "downloads"
_NEG_TTL_SECONDS = 24 * 60 * 60


def _get_client() -> httpx.AsyncClient:
    """Return the pooled download-only AsyncClient."""
    return clients.get_client(
        NAMESPACE,
        headers=useragent.headers(),
        timeout=_PDF_TIMEOUT_SECONDS,
        follow_redirects=True,
    )


_throttle = Throttle(
    namespace=NAMESPACE,
    label=LABEL,
    max_concurrent=2,
    min_gap_seconds=1.0,
    max_pending=5,
    per_host=True,
)


async def _resolve_oa_url(identifier: str, *, force_refresh: bool) -> str | dict[str, Any]:
    """Resolve the OA PDF URL via OpenAlex, returning the URL or an error dict."""
    work = await openalex.get_work(identifier, force_refresh=force_refresh)
    if "error" in work:
        relabelled = {**work, "error": f"{LABEL}: {work['error']}"}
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
    return url


async def download_pdf(identifier: str, *, force_refresh: bool = False) -> dict[str, Any]:
    """Download a generic-DOI or OpenAlex-work PDF via its OpenAlex OA URL into ``manual``."""
    target = routing.resolve_target(identifier)
    return await streaming.cached_pdf_download(
        single_flight=_single_flight,
        namespace=NAMESPACE,
        provider_label=LABEL,
        entity=_NEG_ENTITY,
        canonical=target["canonical"],
        dest=target["pdf_path"],
        resolve_url=lambda: _resolve_oa_url(identifier, force_refresh=force_refresh),
        client_factory=_get_client,
        slot_factory=_throttle.slot,
        timeout=_PDF_TIMEOUT_SECONDS,
        neg_ttl=_NEG_TTL_SECONDS,
        require_pdf=True,
        not_found_message=lambda url: f"Open-access PDF not found at {url} for {identifier}",
        definitive_error_suggestion=imports.IMPORT_SUGGESTION,
        force_refresh=force_refresh,
    )
