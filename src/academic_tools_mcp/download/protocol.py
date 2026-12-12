"""The cached-download protocol every ``download_pdf`` shares.

``cache.cached_lookup``'s file-on-disk sibling, plus the predicate deciding which
failures are worth a negative entry. Kept apart from the transport: what is worth
caching is a policy question, not a wire one.
"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from ..store import cache, singleflight
from . import artifact


def is_definitive_failure(result: dict[str, Any]) -> bool:
    """Whether ``result`` is a permanent failure worth negative-caching (``retryable: False``, excluding ``max_bytes``)."""
    return "error" in result and result.get("retryable") is False and "max_bytes" not in result


async def cached_download(
    *,
    single_flight: singleflight.SingleFlight,
    namespace: str,
    entity: str,
    canonical: str,
    dest: Path,
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    neg_ttl: float,
    force_refresh: bool = False,
    sf_key: Any = None,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the shared cached-download protocol around a provider's ``fetch``.

    Checks the on-disk PDF via ``artifact.cached_hit`` and the negative cache,
    coalescing concurrent calls through ``single_flight`` and returning deep copies.
    Pass a distinct ``sf_key`` when ``fetch`` awaits another getter sharing the same
    ``SingleFlight`` to avoid deadlocking on its own slot.

    ``force_refresh`` invalidates the negative entry and re-fetches without removing
    the existing PDF, so a failed refresh preserves the prior copy. ``extra_fields``
    are merged into successful payloads only.
    """

    def _decorate(result: dict[str, Any]) -> dict[str, Any]:
        if extra_fields and "error" not in result:
            return {**extra_fields, **result}
        return result

    def _short_circuit() -> dict[str, Any] | None:
        # Artifact before negative entry: a force_refresh that 404s leaves a
        # good PDF on disk beside a fresh negative, and the next plain call
        # must serve the PDF.
        hit = artifact.cached_hit(dest)
        if hit is not None:
            return _decorate(hit)
        return cache.get_negative(namespace, entity, canonical)

    async def _fetch_and_record() -> dict[str, Any]:
        result = await fetch()
        if is_definitive_failure(result):
            cache.put_negative(namespace, entity, canonical, result, ttl_seconds=neg_ttl)
        return _decorate(result)

    return await cache.coalesce_cached(
        single_flight=single_flight,
        namespace=namespace,
        entity=entity,
        canonical=canonical,
        short_circuit=_short_circuit,
        fetch=_fetch_and_record,
        force_refresh=force_refresh,
        sf_key=sf_key,
        recheck_on_refresh=False,
    )
