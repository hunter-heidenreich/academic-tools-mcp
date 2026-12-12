"""Shared streaming PDF download helper.

Backs all four ``download_pdf`` paths (arxiv, biorxiv, acl, openaccess). Slot
acquisition stays per-provider — each has its own gap and concurrency caps —
while streaming, size-capping, PDF sniffing and atomic rename are identical.

Streaming is load-bearing: peak memory is one chunk rather than 2× the PDF, and
the size cap fires partway through rather than after the whole response is
buffered in RAM. An error body is bounded the same way.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from ..net import http, stats
from ..store import atomic, singleflight, stems
from ..util import config
from . import artifact, protocol

# Clears an image-heavy preprint; catches a 10 GB non-PDF.
_DEFAULT_MAX_PDF_BYTES = 200_000_000

# Also bounds how far past the cap a run-away response is *read*.
_CHUNK_SIZE = 64 * 1024


async def _error_snippet(response: httpx.Response) -> str:
    """Read and decode the first chunk prefix of an error body without buffering the rest."""
    async for chunk in response.aiter_bytes():
        return chunk[: http.ERROR_SNIPPET_BYTES].decode("utf-8", "replace")
    return ""


def _exceeds_max_bytes_error(message: str, max_bytes: int) -> dict[str, Any]:
    """Structured error dict for responses exceeding ``MAX_PDF_BYTES``."""
    return {"error": message, "retryable": False, "max_bytes": max_bytes}


async def _require_public_url(request: httpx.Request) -> None:
    """Refuse non-HTTP(S) schemes and non-public hosts before sending ``request``.

    Installed as an ``httpx`` request event hook so every redirect hop is checked
    before the transport opens a connection to the redirect target.
    """
    if request.url.scheme not in ("http", "https"):
        raise httpx.UnsupportedProtocol(
            f"Request URL has an unsupported protocol '{request.url.scheme}://'.",
            request=request,
        )
    url = str(request.url)
    if not http.is_public_http_url(url):
        raise httpx.InvalidURL(f"Disallowed non-public host in URL: {url}")


def resolve_max_pdf_bytes() -> int | None:
    """Resolve ``MAX_PDF_BYTES`` (``None`` when disabled; unset/invalid/non-positive uses default)."""
    return config.number(
        "MAX_PDF_BYTES",
        _DEFAULT_MAX_PDF_BYTES,
        cast=int,
        on_nonpositive="default",
    )


def markup_dict(
    response: httpx.Response,
    *,
    label: str,
    kind: str,
    marker: str,
    parse_detail: str,
) -> dict[str, Any]:
    """Validate a fetched markup response against ``MAX_PDF_BYTES`` and ``marker``."""
    max_bytes = resolve_max_pdf_bytes()
    if max_bytes is not None and len(response.content) > max_bytes:
        return _exceeds_max_bytes_error(
            f"{label} {kind} exceeds MAX_PDF_BYTES ({max_bytes} bytes).",
            max_bytes,
        )
    text = response.text
    if marker not in text:
        return http.parse_error_dict(label, detail=parse_detail)
    return {"markup": text}


async def stream_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest: Path,
    *,
    slot_factory: Callable[[], Any],
    namespace: str,
    provider_label: str,
    timeout: float,  # noqa: ASYNC109 — httpx's own timeout, not a cancel scope
    not_found_message: str | None = None,
    require_pdf: bool = False,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Stream a GET response atomically to ``dest`` while holding ``slot_factory()``.

    Enforces ``MAX_PDF_BYTES`` and public-host URL checks (including redirects).
    When ``require_pdf=True``, rejects ``text/html``/``text/plain`` early and
    requires a ``%PDF-`` header in the first chunk. Returns
    ``{path, size_bytes, cached: False}`` or a structured error dict.
    """

    def _err(message: str, *, retryable: bool = False, **extra: Any) -> dict[str, Any]:
        return {"error": message, "retryable": retryable, **extra}

    max_bytes = resolve_max_pdf_bytes()
    written = 0

    try:
        if isinstance(client, httpx.AsyncClient):
            req_hooks = client.event_hooks.setdefault("request", [])
            if _require_public_url not in req_hooks:
                req_hooks.append(_require_public_url)
        elif not http.is_public_http_url(url):
            raise httpx.InvalidURL(f"Disallowed non-public host in URL: {url}")
        stream_kwargs: dict[str, Any] = {"timeout": timeout}
        if headers:
            stream_kwargs["headers"] = headers
        async with slot_factory(), client.stream("GET", url, **stream_kwargs) as response:
            if response.status_code == 404:
                return _err(not_found_message or f"{provider_label}: PDF not found at {url}")
            # Not `>= 400`: a Location-less 3xx lands here, and sniffing one for
            # `%PDF-` would negative-cache a redirect as a landing page.
            if not 200 <= response.status_code < 300:
                return http.response_error_dict(
                    provider_label, response, snippet=await _error_snippet(response)
                )
            if require_pdf:
                content_type = response.headers.get("content-type", "")
                if content_type.lower().lstrip().startswith(("text/html", "text/plain")):
                    return _err(
                        f"{provider_label}: {url} returned an HTML "
                        f"page (Content-Type: {content_type}), not a "
                        "PDF — likely a landing or paywall page."
                    )

            checked_pdf = not require_pdf
            with atomic.staged_write(dest) as stage:
                async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                    if not checked_pdf:
                        # First chunk suffices: ByteChunker shortens only the last.
                        if not artifact.has_pdf_magic(chunk):
                            return _err(
                                f"{provider_label}: {url} did not "
                                "return a PDF (missing %PDF- header) "
                                "— likely a landing or paywall page."
                            )
                        checked_pdf = True
                    if max_bytes is not None and written + len(chunk) > max_bytes:
                        return _exceeds_max_bytes_error(
                            f"{provider_label}: PDF exceeds "
                            f"MAX_PDF_BYTES ({max_bytes} bytes). "
                            "Increase MAX_PDF_BYTES or set it to "
                            "'none' to disable the cap.",
                            max_bytes,
                        )
                    stage.file.write(chunk)
                    written += len(chunk)
                if written == 0:
                    # The %PDF- sniff can't catch this: with no chunks it never ran.
                    return _err(
                        f"{provider_label}: {url} returned an empty body "
                        "(0 bytes) — nothing was cached.",
                        retryable=True,
                    )
                stage.commit()
        return {"path": str(dest), "size_bytes": written, "cached": False}
    except (httpx.InvalidURL, httpx.UnsupportedProtocol) as e:
        return {**http.error_dict(provider_label, e), "retryable": False}
    except http.HTTPX_ERRORS as e:
        return http.error_dict(provider_label, e)
    except OSError as e:
        # Retryable, so a full disk is never recorded against the paper.
        stats.incr(namespace, "cache_write_failures")
        return _err(
            f"{provider_label}: could not write the PDF to {dest}: {e}",
            retryable=True,
        )


async def cached_pdf_download(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    provider_label: str,
    entity: str,
    canonical: str,
    resolve_url: str | Callable[[], Awaitable[str | dict[str, Any]]],
    client_factory: Callable[[], httpx.AsyncClient],
    slot_factory: Callable[[str], Any],
    timeout: float,  # noqa: ASYNC109 — httpx's own timeout, not a cancel scope
    neg_ttl: float,
    not_found_message: str | Callable[[str], str],
    force_refresh: bool = False,
    extra_fields: dict[str, Any] | None = None,
    sf_key: Any = None,
    dest: Path | None = None,
    require_pdf: bool = False,
    definitive_error_suggestion: str | None = None,
) -> dict[str, Any]:
    """Run :func:`protocol.cached_download` around :func:`stream_to_file` for a provider PDF.

    ``resolve_url`` is either a ready PDF URL or an async callback returning a URL
    string or an error dict (short-circuiting before any stream is opened).
    """
    target_dest = dest if dest is not None else stems.pdf_path(namespace, canonical)

    async def _fetch() -> dict[str, Any]:
        if callable(resolve_url):
            resolved = await resolve_url()
            if isinstance(resolved, dict):
                return resolved
            url = resolved
        else:
            url = resolve_url
        nf_msg = not_found_message(url) if callable(not_found_message) else not_found_message
        result = await stream_to_file(
            client_factory(),
            url,
            target_dest,
            slot_factory=lambda: slot_factory(url),
            namespace=namespace,
            provider_label=provider_label,
            timeout=timeout,
            require_pdf=require_pdf,
            not_found_message=nf_msg,
        )
        if definitive_error_suggestion and protocol.is_definitive_failure(result):
            return {**result, "suggestion": definitive_error_suggestion}
        return result

    return await protocol.cached_download(
        single_flight=single_flight,
        namespace=namespace,
        entity=entity,
        canonical=canonical,
        dest=target_dest,
        fetch=_fetch,
        neg_ttl=neg_ttl,
        force_refresh=force_refresh,
        extra_fields=extra_fields,
        sf_key=sf_key,
    )
