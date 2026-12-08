"""Shared cached JSON and markup GET protocols for providers.

Lives inside ``providers/`` so ``store/cache.py`` stays decoupled from
``net/http.py`` and ``httpx``, while every provider shares one 404 → parse →
cache ordering.
"""

from collections.abc import Awaitable, Callable, Hashable
from typing import Any

import httpx

from ..net import http
from ..store import cache, singleflight


async def cached_json_get(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    label: str,
    entity: str,
    canonical: str,
    positive_ttl: float,
    fetch_response: Callable[[], Awaitable[httpx.Response]],
    parse: Callable[[Any], dict[str, Any] | None],
    not_found_error: str,
    url_guard: Callable[[], bool] | None = None,
    on_404: Callable[[], Awaitable[str]] | None = None,
    error_fn: Callable[[Exception], dict[str, Any]] | None = None,
    on_stored: Callable[[dict[str, Any]], None] | None = None,
    neg_ttl: float | None = None,
    force_refresh: bool = False,
    sf_key: Hashable | None = None,
) -> dict[str, Any]:
    """Run the shared single-flight cached JSON GET protocol.

    Order: optional ``url_guard`` → ``fetch_response`` → 404 negative cache →
    ``raise_for_status`` + ``.json()`` → ``parse`` shape guard → ``cache.put``
    → optional ``on_stored``. Parse/transport errors stay retryable and uncached.
    """

    async def _fetch() -> dict[str, Any]:
        if url_guard is not None and not url_guard():
            return http.not_found(not_found_error)

        try:
            response = await fetch_response()
            if response.status_code == 404:
                msg = await on_404() if on_404 is not None else not_found_error
                err = http.not_found(msg)
                if neg_ttl is None:
                    cache.put_negative(namespace, entity, canonical, err)
                else:
                    cache.put_negative(namespace, entity, canonical, err, ttl_seconds=neg_ttl)
                return err
            response.raise_for_status()
            data = response.json()
        except http.JSON_PARSE_ERRORS:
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
