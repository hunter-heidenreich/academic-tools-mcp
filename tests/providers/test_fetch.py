"""Direct unit tests for the shared provider JSON fetch protocol (``providers.fetch``)."""

import httpx
import pytest

from academic_tools_mcp.providers import fetch
from academic_tools_mcp.store import cache, singleflight


def _resp(status: int = 200, *, json_body: object = None, content: bytes | None = None):
    request = httpx.Request("GET", "https://example.org/items/1")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    return httpx.Response(status, json=json_body, request=request)


class TestCachedJsonGet:
    @pytest.mark.asyncio
    async def test_url_guard_refuses_without_fetching_or_caching(self):
        calls = 0

        async def _fetch_resp():
            nonlocal calls
            calls += 1
            return _resp(200, json_body={"id": "1"})

        result = await fetch.cached_json_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="items",
            canonical="bad",
            positive_ttl=60.0,
            fetch_response=_fetch_resp,
            parse=lambda d: d if isinstance(d, dict) else None,
            not_found_error="Not found: bad",
            url_guard=lambda: False,
        )
        assert result == {"error": "Not found: bad", "not_found": True}
        assert calls == 0
        assert cache.get_negative("probe", "items", "bad") is None

    @pytest.mark.asyncio
    async def test_404_uses_on_404_and_negative_caches(self):
        calls = 0
        sf = singleflight.SingleFlight()

        async def _fetch_resp():
            nonlocal calls
            calls += 1
            return _resp(404)

        async def _on_404() -> str:
            return "Custom 404 message"

        kwargs = {
            "single_flight": sf,
            "namespace": "probe",
            "label": "Probe",
            "entity": "items",
            "canonical": "missing",
            "positive_ttl": 60.0,
            "fetch_response": _fetch_resp,
            "parse": lambda d: d,
            "not_found_error": "Default 404",
            "on_404": _on_404,
            "neg_ttl": 120.0,
        }
        first = await fetch.cached_json_get(**kwargs)
        second = await fetch.cached_json_get(**kwargs)
        assert first == {"error": "Custom 404 message", "not_found": True}
        assert second == first
        assert calls == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            _resp(200, content=b"{ broken"),
            _resp(200, json_body=["wrong-shape"]),
        ],
    )
    async def test_malformed_json_or_parse_none_is_retryable_and_uncached(self, response):
        result = await fetch.cached_json_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="items",
            canonical="k1",
            positive_ttl=60.0,
            fetch_response=lambda: _async_return(response),
            parse=lambda d: d if isinstance(d, dict) else None,
            not_found_error="Not found",
        )
        assert result["retryable"] is True
        assert "Probe" in result["error"]
        assert cache.get("probe", "items", "k1") is None
        assert cache.get_negative("probe", "items", "k1") is None

    @pytest.mark.asyncio
    async def test_httpx_error_uses_custom_error_fn_and_is_uncached(self):
        seen: list[Exception] = []

        def _err_fn(exc: Exception) -> dict[str, object]:
            seen.append(exc)
            return {"error": "custom-403", "retryable": False}

        result = await fetch.cached_json_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="items",
            canonical="k2",
            positive_ttl=60.0,
            fetch_response=lambda: _async_return(_resp(403, content=b"denied")),
            parse=lambda d: d,
            not_found_error="Not found",
            error_fn=_err_fn,
        )
        assert result == {"error": "custom-403", "retryable": False}
        assert len(seen) == 1
        assert cache.get_negative("probe", "items", "k2") is None

    @pytest.mark.asyncio
    async def test_success_caches_invokes_on_stored_and_honors_force_refresh(self):
        stored: list[dict[str, object]] = []
        calls = 0
        sf = singleflight.SingleFlight()

        async def _fetch_resp():
            nonlocal calls
            calls += 1
            return _resp(200, json_body={"v": calls})

        async def _call(*, force_refresh: bool = False):
            return await fetch.cached_json_get(
                single_flight=sf,
                namespace="probe",
                label="Probe",
                entity="items",
                canonical="k3",
                positive_ttl=60.0,
                fetch_response=_fetch_resp,
                parse=lambda d: d if isinstance(d, dict) else None,
                not_found_error="Not found",
                on_stored=stored.append,
                force_refresh=force_refresh,
                sf_key=("items", "k3"),
            )

        assert await _call() == {"v": 1}
        assert await _call() == {"v": 1}
        assert calls == 1
        assert stored == [{"v": 1}]

        assert await _call(force_refresh=True) == {"v": 2}
        assert calls == 2
        assert stored == [{"v": 1}, {"v": 2}]


async def _async_return(value: httpx.Response) -> httpx.Response:
    return value
