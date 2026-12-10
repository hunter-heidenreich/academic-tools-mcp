"""Direct unit tests for the shared provider fetch protocols (``providers.fetch``)."""

import httpx
import pytest

from academic_tools_mcp.providers import fetch
from academic_tools_mcp.store import cache, singleflight


def _resp(status: int = 200, *, json_body: object = None, content: bytes | None = None):
    request = httpx.Request("GET", "https://example.org/items/1")
    if content is not None:
        return httpx.Response(status, content=content, request=request)
    return httpx.Response(status, json=json_body, request=request)


class TestJsonGet:
    @pytest.mark.asyncio
    async def test_returns_parsed_json_on_200(self):
        data, err = await fetch.json_get(
            lambda: _async_return(_resp(200, json_body={"items": [1, 2]})),
            label="Probe",
        )
        assert err is None
        assert data == {"items": [1, 2]}

    @pytest.mark.asyncio
    async def test_malformed_json_returns_retryable_parse_error(self):
        data, err = await fetch.json_get(
            lambda: _async_return(_resp(200, content=b"{ broken")),
            label="Probe",
        )
        assert data is None
        assert err is not None and err["retryable"] is True
        assert "Probe" in err["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "outcome",
        [
            _resp(503, content=b"down"),
            _resp(429, content=b"slow down"),
            httpx.ReadTimeout("slow", request=httpx.Request("GET", "https://example.org/items/1")),
        ],
    )
    async def test_http_and_transport_errors_are_retryable(self, outcome):
        async def _fetch():
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        data, err = await fetch.json_get(_fetch, label="Probe")
        assert data is None
        assert err is not None and err["retryable"] is True

    @pytest.mark.asyncio
    async def test_custom_error_fn_overrides_default_error_dict(self):
        data, err = await fetch.json_get(
            lambda: _async_return(_resp(403, content=b"denied")),
            label="Probe",
            error_fn=lambda _e: {"error": "custom", "retryable": False},
        )
        assert data is None
        assert err == {"error": "custom", "retryable": False}


class TestCachedMarkupGet:
    @pytest.mark.asyncio
    async def test_200_valid_markup_returned_and_not_positive_cached(self):
        body = "<article>ok</article>"
        result = await fetch.cached_markup_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="jats",
            canonical="k1",
            neg_ttl=60.0,
            fetch_response=lambda _nf: _async_return(_resp(200, content=body.encode())),
            not_found_error="Missing",
            kind="JATS XML",
            marker="<article",
            parse_detail="was not a JATS article",
        )
        assert result == {"markup": body}
        assert cache.get("probe", "jats", "k1") is None

    @pytest.mark.asyncio
    async def test_404_negative_caches_and_force_refresh_bypasses(self):
        sf = singleflight.SingleFlight()
        responses = [_resp(404, content=b"gone"), _resp(200, content=b"<article>fresh</article>")]
        calls = 0

        async def _fetch(_nf):
            nonlocal calls
            calls += 1
            return responses[calls - 1]

        kwargs = {
            "single_flight": sf,
            "namespace": "probe",
            "label": "Probe",
            "entity": "jats",
            "canonical": "k404",
            "neg_ttl": 60.0,
            "fetch_response": _fetch,
            "not_found_error": "No markup",
            "kind": "JATS XML",
            "marker": "<article",
            "parse_detail": "was not a JATS article",
        }
        first = await fetch.cached_markup_get(**kwargs)
        second = await fetch.cached_markup_get(**kwargs)
        assert first == second == {"error": "No markup", "not_found": True}
        assert calls == 1

        refreshed = await fetch.cached_markup_get(**kwargs, force_refresh=True)
        assert refreshed == {"markup": "<article>fresh</article>"}
        assert calls == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            _resp(503, content=b"down"),
            _resp(429, content=b"rate limited"),
            _resp(200, content=b"<html>not an article</html>"),
        ],
    )
    async def test_transient_or_missing_marker_is_retryable_and_uncached(self, response):
        result = await fetch.cached_markup_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="jats",
            canonical="kbad",
            neg_ttl=60.0,
            fetch_response=lambda _nf: _async_return(response),
            not_found_error="Missing",
            kind="JATS XML",
            marker="<article",
            parse_detail="was not a JATS article",
        )
        assert result["retryable"] is True
        assert cache.get_negative("probe", "jats", "kbad") is None

    @pytest.mark.asyncio
    async def test_body_over_max_pdf_bytes_is_refused(self, monkeypatch):
        monkeypatch.setenv("MAX_PDF_BYTES", "10")
        result = await fetch.cached_markup_get(
            single_flight=singleflight.SingleFlight(),
            namespace="probe",
            label="Probe",
            entity="jats",
            canonical="kbig",
            neg_ttl=60.0,
            fetch_response=lambda _nf: _async_return(
                _resp(200, content=b"<article>longer than ten bytes</article>")
            ),
            not_found_error="Missing",
            kind="JATS XML",
            marker="<article",
            parse_detail="was not a JATS article",
        )
        assert result["retryable"] is False
        assert result["max_bytes"] == 10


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
