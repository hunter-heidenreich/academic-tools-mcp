"""Shared cached JSON and markup GET protocols for providers.

Lives inside ``providers/`` so ``store/cache.py`` stays decoupled from
``net/http.py`` and ``httpx``, while every provider shares one 404 → parse →
cache ordering.
"""

from collections.abc import Awaitable, Callable, Hashable
from typing import Any
from xml.etree import ElementTree as ET

import httpx
from defusedxml import DefusedXmlException

from ..download import streaming
from ..net import http, stats
from ..store import cache, singleflight

XML_PARSE_ERRORS = (ET.ParseError, DefusedXmlException)


def decode_json(
    response: httpx.Response,
    *,
    label: str,
    error_fn: Callable[[Exception], dict[str, Any]] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Check status and decode JSON from ``response``, returning ``(data, None)`` or ``(None, err)``."""
    try:
        response.raise_for_status()
        return response.json(), None
    except http.JSON_PARSE_ERRORS:
        return None, http.parse_error_dict(label)
    except http.HTTPX_ERRORS as e:
        return None, error_fn(e) if error_fn is not None else http.error_dict(label, e)


async def json_get(
    fetch_response: Callable[[], Awaitable[httpx.Response]],
    *,
    label: str,
    error_fn: Callable[[Exception], dict[str, Any]] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """Run an uncached JSON GET, returning ``(data, None)`` or ``(None, error_dict)``."""
    try:
        response = await fetch_response()
    except http.HTTPX_ERRORS as e:
        return None, error_fn(e) if error_fn is not None else http.error_dict(label, e)
    return decode_json(response, label=label, error_fn=error_fn)


def _put_negative(
    namespace: str, entity: str, canonical: str, err: dict[str, Any], neg_ttl: float | None
) -> None:
    if neg_ttl is None:
        cache.put_negative(namespace, entity, canonical, err)
    else:
        cache.put_negative(namespace, entity, canonical, err, ttl_seconds=neg_ttl)


async def _cached_response_get(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    label: str,
    entity: str,
    canonical: str,
    positive_ttl: float,
    fetch_response: Callable[[], Awaitable[httpx.Response]],
    decode: Callable[[httpx.Response], Any],
    parse: Callable[[Any], dict[str, Any] | None],
    not_found_error: str,
    decode_errors: tuple[type[Exception], ...] = (),
    url_guard: Callable[[], bool] | None = None,
    on_404: Callable[[], Awaitable[str]] | None = None,
    error_fn: Callable[[Exception], dict[str, Any]] | None = None,
    on_stored: Callable[[dict[str, Any]], Any] | None = None,
    neg_ttl: float | None = None,
    force_refresh: bool = False,
    sf_key: Hashable | None = None,
) -> dict[str, Any]:
    async def _fetch() -> dict[str, Any]:
        if url_guard is not None and not url_guard():
            return http.not_found(not_found_error)

        try:
            response = await fetch_response()
            if response.status_code == 404:
                msg = await on_404() if on_404 is not None else not_found_error
                err = http.not_found(msg)
                _put_negative(namespace, entity, canonical, err, neg_ttl)
                return err
            response.raise_for_status()
            data = decode(response)
        except decode_errors:
            return http.parse_error_dict(label)
        except http.HTTPX_ERRORS as e:
            return error_fn(e) if error_fn is not None else http.error_dict(label, e)

        record = parse(data)
        if record is None:
            return http.parse_error_dict(label)

        cache.put(namespace, entity, canonical, record)
        if on_stored is not None:
            on_stored(record)
        return record

    return await cache.cached_lookup(
        single_flight=single_flight,
        namespace=namespace,
        entity=entity,
        canonical=canonical,
        positive_ttl=positive_ttl,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=sf_key,
    )


async def cached_record_fetch(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    label: str,
    entity: str,
    canonical: str,
    positive_ttl: float,
    fetch_record: Callable[[], Awaitable[dict[str, Any] | None]],
    not_found_error: str,
    decode_errors: tuple[type[Exception], ...] = (),
    neg_ttl: float | None = None,
    force_refresh: bool = False,
    sf_key: Hashable | None = None,
) -> dict[str, Any]:
    """Run single-flight cached lookup around a multi-step record fetcher.

    ``fetch_record`` returns a parsed record (positive-cached), ``None`` for a
    definitive miss (negative-cached), or an error dict with ``"error"`` (uncached).
    """

    async def _fetch() -> dict[str, Any]:
        try:
            record = await fetch_record()
        except decode_errors:
            return http.parse_error_dict(label)
        except http.HTTPX_ERRORS as e:
            return http.error_dict(label, e)

        if record is None:
            err = http.not_found(not_found_error)
            _put_negative(namespace, entity, canonical, err, neg_ttl)
            return err
        if "error" in record:
            return record
        cache.put(namespace, entity, canonical, record)
        return record

    return await cache.cached_lookup(
        single_flight=single_flight,
        namespace=namespace,
        entity=entity,
        canonical=canonical,
        positive_ttl=positive_ttl,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=sf_key,
    )


async def cached_json_get(**kwargs: Any) -> dict[str, Any]:
    """Run the shared single-flight cached JSON GET protocol.

    Order: optional ``url_guard`` → ``fetch_response`` → 404 negative cache →
    ``raise_for_status`` + ``.json()`` → ``parse`` shape guard → ``cache.put``
    → optional ``on_stored``. Parse/transport errors stay retryable and uncached.
    """
    return await _cached_response_get(
        decode=lambda r: r.json(),
        decode_errors=http.JSON_PARSE_ERRORS,
        **kwargs,
    )


async def cached_text_get(**kwargs: Any) -> dict[str, Any]:
    """Run the shared single-flight cached text/HTML GET protocol."""
    return await _cached_response_get(
        decode=lambda r: r.text,
        **kwargs,
    )


async def cached_markup_get(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    label: str,
    entity: str,
    canonical: str,
    neg_ttl: float,
    fetch_response: Callable[
        [Callable[[str], dict[str, Any]]],
        Awaitable[httpx.Response | dict[str, Any]],
    ],
    not_found_error: str,
    kind: str,
    marker: str,
    parse_detail: str,
    force_refresh: bool = False,
    sf_key: Hashable | None = None,
) -> dict[str, Any]:
    """Run the negative-cached markup GET protocol (JATS XML / arXiv HTML).

    ``fetch_response`` receives a ``not_found(msg)`` helper that negative-caches
    and returns a ``not_found`` error dict; it returns either an ``httpx.Response``
    or an early error dict. Converted markdown is the only positive cache.
    """

    async def _fetch() -> dict[str, Any]:
        def _not_found(msg: str) -> dict[str, Any]:
            err = http.not_found(msg)
            cache.put_negative(namespace, entity, canonical, err, ttl_seconds=neg_ttl)
            return err

        try:
            result = await fetch_response(_not_found)
            if isinstance(result, dict):
                return result
            if result.status_code == 404:
                return _not_found(not_found_error)
            result.raise_for_status()
        except http.HTTPX_ERRORS as e:
            return http.error_dict(label, e)

        max_bytes = streaming.resolve_max_pdf_bytes()
        if max_bytes is not None and len(result.content) > max_bytes:
            return {
                "error": f"{label} {kind} exceeds MAX_PDF_BYTES ({max_bytes} bytes).",
                "retryable": False,
                "max_bytes": max_bytes,
            }
        text = result.text
        if marker not in text:
            return http.parse_error_dict(label, detail=parse_detail)
        return {"markup": text}

    return await cache.cached_lookup(
        single_flight=single_flight,
        namespace=namespace,
        entity=entity,
        canonical=canonical,
        fetch=_fetch,
        force_refresh=force_refresh,
        sf_key=sf_key,
    )


async def cached_jats_get(**kwargs: Any) -> dict[str, Any]:
    """Run :func:`cached_markup_get` with standard JATS XML settings."""
    return await cached_markup_get(
        entity="jats",
        kind="JATS XML",
        marker="<article",
        parse_detail="was not a JATS article",
        **kwargs,
    )


async def coalesce_batch_chunk(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    entity: str,
    chunk: list[str],
    fetch_chunk: Callable[[list[str]], Awaitable[dict[str, dict[str, Any]]]],
    force_refresh: bool = False,
) -> dict[str, dict[str, Any]]:
    """Coalesce one batch chunk via single-flight and book one ``cache_misses`` per key."""
    sf_key = (f"{entity}_batch", tuple(sorted(chunk)), force_refresh)

    async def _runner() -> dict[str, dict[str, Any]]:
        for _ in chunk:
            stats.incr(namespace, "cache_misses")
        return await fetch_chunk(chunk)

    return await single_flight.do(sf_key, _runner)


def account_batch_misses(
    *,
    namespace: str,
    entity: str,
    chunk: list[str],
    out: dict[str, dict[str, Any]],
    trustworthy: bool,
    not_found_message: Callable[[str], str],
    neg_ttl: float | None = None,
) -> None:
    """Fill missing chunk keys in ``out`` as definitive negative-cached misses or retryable."""
    for canonical in chunk:
        if canonical in out:
            continue
        err = http.not_found(not_found_message(canonical))
        if trustworthy:
            _put_negative(namespace, entity, canonical, err, neg_ttl)
        else:
            err = {"error": err["error"], "retryable": True}
        out[canonical] = err
