import os
import time

import httpx
import pytest

from academic_tools_mcp.download import protocol
from academic_tools_mcp.net import clients
from academic_tools_mcp.providers import arxiv
from academic_tools_mcp.store import cache
from tests.helpers.download_fakes import (
    install_stream,
    mock_stream_response,
    passthrough_slot as _passthrough_slot,
    streaming_client,
)
from tests.helpers.json_transport import (
    stub_no_network,
    stub_text_responses,
    stub_transport,
)

# ---------------------------------------------------------------------------
# Feed builders
# ---------------------------------------------------------------------------


def _feed(*entries: str, total: str = "1") -> str:
    """An Atom search feed wrapping *entries*, with a totalResults of *total*."""
    body = "".join(entries)
    return (
        '<?xml version="1.0"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        "  <opensearch:totalResults"
        ' xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
        f"{total}</opensearch:totalResults>\n{body}</feed>"
    )


def _search_entry(arxiv_id: str, title: str = "A Paper") -> str:
    return (
        f"  <entry>\n    <id>http://arxiv.org/abs/{arxiv_id}</id>\n"
        f"    <title>{title}</title>\n    <summary>An abstract.</summary>\n"
        "    <published>2023-01-01T00:00:00Z</published>\n"
        "    <updated>2023-01-01T00:00:00Z</updated>\n"
        "    <author><name>Jane Doe</name></author>\n  </entry>\n"
    )


# arXiv answers a malformed search_query with this entry: HTTP 400 now, 200 before.
_ERROR_ENTRY = (
    "  <entry>\n"
    "    <id>http://arxiv.org/api/errors#incorrect_id_format_for_x</id>\n"
    "    <title>Error</title>\n"
    "    <summary>incorrect id format for x</summary>\n"
    "    <published>2023-01-01T00:00:00Z</published>\n"
    "    <updated>2023-01-01T00:00:00Z</updated>\n"
    "    <author><name>arXiv api core</name></author>\n"
    "  </entry>\n"
)


# ---------------------------------------------------------------------------
# User-Agent / client headers
# ---------------------------------------------------------------------------


class TestUserAgent:
    def test_descriptive_ua_sent_without_mailto(self, monkeypatch):
        # arXiv throttles generic library User-Agents harder, so a descriptive
        # UA is sent even when no contact email is configured.
        monkeypatch.delenv("ARXIV_MAILTO", raising=False)
        headers = arxiv._build_headers()
        ua = headers["User-Agent"]
        assert ua.startswith("academic-tools-mcp/")
        assert "python-httpx" not in ua
        assert "mailto:" not in ua

    def test_mailto_appended_when_configured(self, monkeypatch):
        monkeypatch.setenv("ARXIV_MAILTO", "ops@example.com")
        ua = arxiv._build_headers()["User-Agent"]
        assert "mailto:ops@example.com" in ua

    def test_get_client_bakes_in_headers(self, monkeypatch):
        monkeypatch.setenv("ARXIV_MAILTO", "ops@example.com")
        captured: dict = {}

        def fake_get_client(name, **kwargs):
            captured["name"] = name
            captured["kwargs"] = kwargs
            return object()

        monkeypatch.setattr(arxiv.clients, "get_client", fake_get_client)
        arxiv._get_client()

        assert captured["name"] == arxiv.NAMESPACE
        assert "mailto:ops@example.com" in captured["kwargs"]["headers"]["User-Agent"]


# ---------------------------------------------------------------------------
# Malformed / hostile XML
# ---------------------------------------------------------------------------


class TestMalformedXml:
    @pytest.mark.asyncio
    async def test_get_paper_malformed_xml_returns_retryable_and_is_not_cached(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, "<feed><entry></fe", provider=arxiv)

        result = await arxiv.get_paper("2301.00001")

        assert result.get("retryable") is True
        canonical = arxiv.canonical_arxiv_id("2301.00001")
        assert cache.get_negative(arxiv.NAMESPACE, "papers", canonical) is None

        await arxiv.get_paper("2301.00001")
        assert len(requests) == 2

    @pytest.mark.asyncio
    async def test_search_papers_malformed_xml_returns_error(self, monkeypatch):
        stub_text_responses(monkeypatch, "<feed><entry></fe", provider=arxiv)

        result = await arxiv.search_papers("attention is all you need")

        assert "error" in result

    @pytest.mark.asyncio
    async def test_get_paper_xml_bomb_rejected(self, monkeypatch):
        # Entity-expansion ("billion laughs") payload. The entity sits in
        # the title of an otherwise-valid entry: a parser that *expands*
        # entities would return a valid paper (no error), so this test
        # only passes once the parser FORBIDS internal entities and we
        # surface a structured error instead.
        bomb = """<?xml version="1.0"?>
<!DOCTYPE feed [
  <!ENTITY a "aaaaaaaaaa">
  <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
  <!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">
]>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2301.00001v1</id>
    <title>&c;</title>
    <summary>Summary.</summary>
    <published>2023-01-01T00:00:00Z</published>
    <updated>2023-01-01T00:00:00Z</updated>
    <author><name>Jane Doe</name></author>
  </entry>
</feed>"""
        stub_text_responses(monkeypatch, bomb, provider=arxiv)

        result = await arxiv.get_paper("2301.00001")

        assert "error" in result


class TestSearchOpportunisticCache:
    @pytest.mark.asyncio
    async def test_refreshes_stale_entry(self, monkeypatch):
        # search_papers opportunistically warms the per-paper cache. A
        # stale entry (past the positive TTL) must be refreshed by newer
        # search data, not skipped.
        canonical = arxiv.canonical_arxiv_id("2301.00001")
        cache.put(arxiv.NAMESPACE, "papers", canonical, {"title": "Stale Title", "id": "old"})

        # Age the cached entry well past the positive TTL.
        path = cache.cache_dir(arxiv.NAMESPACE, "papers") / f"{cache._cache_key(canonical)}.json"
        old = time.time() - (arxiv._POSITIVE_TTL_SECONDS + 86400)
        os.utime(path, (old, old))

        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v2", "Fresh Title")), provider=arxiv
        )

        await arxiv.search_papers("anything")

        refreshed = cache.get(arxiv.NAMESPACE, "papers", canonical)
        assert refreshed is not None
        assert refreshed["title"] == "Fresh Title"


class TestVersionedIdentity:
    """Regression: an explicitly-versioned request must never be answered
    from a different version's cache entry."""

    def _install(self, monkeypatch):
        """Serve a version-specific feed based on the requested id."""

        def handler(request: httpx.Request) -> httpx.Response:
            ident = request.url.params.get("id_list", "")
            version = "v2" if ident.endswith("v2") else "v1"
            title = "Version Two Title" if version == "v2" else "Version One Title"
            return httpx.Response(200, text=_feed(_search_entry(f"2301.00001{version}", title)))

        return stub_transport(monkeypatch, handler, provider=arxiv)

    @pytest.mark.asyncio
    async def test_v2_after_v1_is_not_served_v1(self, monkeypatch):
        requests = self._install(monkeypatch)

        v1 = await arxiv.get_paper("2301.00001v1")
        v2 = await arxiv.get_paper("2301.00001v2")

        assert v1["title"] == "Version One Title"
        assert v2["title"] == "Version Two Title", (
            "v2 was served v1's cached record — the version-stripped key is back"
        )
        assert [r.url.params["id_list"] for r in requests] == ["2301.00001v1", "2301.00001v2"]

    @pytest.mark.asyncio
    async def test_same_version_twice_still_hits_cache(self, monkeypatch):
        requests = self._install(monkeypatch)

        first = await arxiv.get_paper("2301.00001v2")
        second = await arxiv.get_paper("2301.00001v2")

        assert first["title"] == second["title"] == "Version Two Title"
        assert len(requests) == 1, "a repeat of the same version must not re-fetch"

    @pytest.mark.asyncio
    async def test_pdf_paths_differ_per_version(self):
        from academic_tools_mcp import manual

        v1 = manual.resolve_target("2301.00001v1")["pdf_path"]
        v2 = manual.resolve_target("2301.00001v2")["pdf_path"]
        bare = manual.resolve_target("2301.00001")["pdf_path"]
        assert len({str(v1), str(v2), str(bare)}) == 3


# ---------------------------------------------------------------------------
# search_papers: cap, error entry, totalResults, warming
# ---------------------------------------------------------------------------


class TestSearchMaxResults:
    """The cap is a boundary: exactly at it must pass, one past it must clamp."""

    @pytest.mark.parametrize(
        ("requested", "sent"),
        [
            (-5, "1"),
            (0, "1"),
            (1, "1"),
            (10, "10"),
            (arxiv.MAX_SEARCH_RESULTS, str(arxiv.MAX_SEARCH_RESULTS)),
            (arxiv.MAX_SEARCH_RESULTS + 1, str(arxiv.MAX_SEARCH_RESULTS)),
            (10_000, str(arxiv.MAX_SEARCH_RESULTS)),
        ],
    )
    @pytest.mark.asyncio
    async def test_max_results_is_clamped_to_the_cap(self, monkeypatch, requested, sent):
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        await arxiv.search_papers("anything", max_results=requested)

        assert requests[0].url.params["max_results"] == sent

    @pytest.mark.asyncio
    async def test_the_tool_bound_is_the_provider_constant(self):
        """`search_arxiv`'s validation bound is arxiv's constant, not a copy of it."""
        from academic_tools_mcp.tools import search as search_tools

        field = search_tools.search_arxiv.__annotations__["max_results"].__metadata__[0]
        assert [m.le for m in field.metadata if hasattr(m, "le")] == [arxiv.MAX_SEARCH_RESULTS]
        assert str(arxiv.MAX_SEARCH_RESULTS) in field.description


class TestSearchPagingAndSort:
    @pytest.mark.asyncio
    async def test_start_and_sort_reach_the_request(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        await arxiv.search_papers(
            "anything", max_results=5, start=40, sort_by="updated", sort_order="ascending"
        )

        assert dict(requests[0].url.params) == {
            "search_query": "anything",
            "start": "40",
            "max_results": "5",
            "sortBy": "lastUpdatedDate",
            "sortOrder": "ascending",
        }

    @pytest.mark.parametrize(
        ("sort_by", "sent"), [("relevance", "relevance"), ("submitted", "submittedDate")]
    )
    @pytest.mark.asyncio
    async def test_each_sort_name_maps_to_the_api_value(self, monkeypatch, sort_by, sent):
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        await arxiv.search_papers("anything", sort_by=sort_by)

        assert requests[0].url.params["sortBy"] == sent

    @pytest.mark.asyncio
    async def test_a_negative_start_is_clamped(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        await arxiv.search_papers("anything", start=-5)

        assert requests[0].url.params["start"] == "0"

    @pytest.mark.asyncio
    async def test_a_page_ending_exactly_at_the_window_is_requested(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        result = await arxiv.search_papers(
            "anything", max_results=10, start=arxiv.MAX_SEARCH_WINDOW - 10
        )

        assert "error" not in result
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_one_result_past_the_window_is_refused_without_a_request(self, monkeypatch):
        """arXiv answers this with a 500, which the retry path would read as transient."""
        requests = stub_text_responses(monkeypatch, _feed(total="0"), provider=arxiv)

        result = await arxiv.search_papers(
            "anything", max_results=10, start=arxiv.MAX_SEARCH_WINDOW - 9
        )

        assert result["retryable"] is False
        assert result["beyond_window"] is True
        assert requests == []


class TestSearchErrorEntry:
    @pytest.mark.asyncio
    async def test_arxiv_error_entry_is_not_returned_as_a_hit(self, monkeypatch):
        """Regression: a rejected query surfaced as a result whose id was an errors URL."""
        stub_text_responses(monkeypatch, _feed(_ERROR_ENTRY), provider=arxiv)

        result = await arxiv.search_papers("ti:(unbalanced")

        assert "entries" not in result
        assert "incorrect id format" in result["error"]
        assert result["retryable"] is False
        assert not list(cache.cache_dir(arxiv.NAMESPACE, "papers").glob("*.json"))

    @pytest.mark.asyncio
    async def test_a_400_carrying_the_entry_is_a_rejection(self, monkeypatch):
        """Regression: since arXiv's cloud migration the rejection arrives as a 400."""
        stub_text_responses(monkeypatch, (400, _feed(_ERROR_ENTRY)), provider=arxiv)

        result = await arxiv.search_papers("ti:(unbalanced")

        assert result == {
            "error": "arXiv rejected the search query: incorrect id format for x",
            "retryable": False,
        }
        assert not list(cache.cache_dir(arxiv.NAMESPACE, "papers").glob("*.json"))

    @pytest.mark.parametrize("body", ["<html>Bad Request</html>", _feed(total="0"), ""])
    @pytest.mark.asyncio
    async def test_a_400_without_the_entry_stays_unclassified(self, monkeypatch, body):
        """Not a rejection and not a parse error: neither flag, so no retry and no rewrite."""
        stub_text_responses(monkeypatch, (400, body), provider=arxiv)

        result = await arxiv.search_papers("ti:attention")

        assert result["error"].startswith("arXiv HTTP 400")
        assert "retryable" not in result
        assert "not_found" not in result


class TestSearchTotalResults:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1", 1),
            ("0", 0),
            ("12345", 12345),
            ("  7  ", 7),
            ("", 0),
            ("many", 0),
            ("-3", 0),
            ("1.5", 0),
            # `isdigit` accepts a superscript that `int()` rejects; `isdecimal`
            # does not, which is what keeps a ValueError out of the response.
            ("²", 0),
        ],
    )
    @pytest.mark.asyncio
    async def test_total_results_degrades_to_zero_rather_than_raising(
        self, monkeypatch, raw, expected
    ):
        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v1"), total=raw), provider=arxiv
        )

        result = await arxiv.search_papers("anything")

        assert result["total_results"] == expected

    @pytest.mark.asyncio
    async def test_a_missing_total_results_element_is_zero(self, monkeypatch):
        stub_text_responses(
            monkeypatch,
            '<?xml version="1.0"?>\n<feed xmlns="http://www.w3.org/2005/Atom">'
            f"{_search_entry('2301.00001v1')}</feed>",
            provider=arxiv,
        )

        result = await arxiv.search_papers("anything")

        assert result["total_results"] == 0
        assert len(result["entries"]) == 1


class TestSearchFailurePaths:
    @pytest.mark.asyncio
    async def test_http_error_returns_the_structured_contract(self, monkeypatch):
        stub_text_responses(monkeypatch, (503, ""), provider=arxiv)

        result = await arxiv.search_papers("anything")

        assert "entries" not in result
        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_entity_expansion_payload_is_refused(self, monkeypatch):
        """defusedxml refuses the bomb; search classifies it as get_paper does."""
        bomb = (
            '<?xml version="1.0"?>\n'
            "<!DOCTYPE feed [\n"
            '  <!ENTITY a "aaaaaaaaaa">\n'
            '  <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">\n'
            "]>\n"
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>&b;</title></entry></feed>'
        )
        stub_text_responses(monkeypatch, bomb, provider=arxiv)

        result = await arxiv.search_papers("anything")

        assert "entries" not in result
        assert result["retryable"] is True


class TestSearchWarmsBothKeys:
    @pytest.mark.asyncio
    async def test_both_the_versioned_and_the_bare_key_are_warmed(self, monkeypatch):
        """A search hit is the current version, so it answers both lookups."""
        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v7", "Fresh")), provider=arxiv
        )

        await arxiv.search_papers("anything")

        for key in ("2301.00001v7", "2301.00001"):
            entry = cache.get(arxiv.NAMESPACE, "papers", key)
            assert entry is not None, key
            assert entry["title"] == "Fresh"

    @pytest.mark.asyncio
    async def test_a_within_ttl_entry_is_never_clobbered(self, monkeypatch):
        """The probe is TTL-aware, not a presence test — but a live entry wins."""
        cache.put(arxiv.NAMESPACE, "papers", "2301.00001v7", {"title": "Live", "id": "kept"})
        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v7", "Fresh")), provider=arxiv
        )

        await arxiv.search_papers("anything")

        assert cache.get(arxiv.NAMESPACE, "papers", "2301.00001v7")["title"] == "Live"
        # The bare key had no entry, so it is warmed from the search hit.
        assert cache.get(arxiv.NAMESPACE, "papers", "2301.00001")["title"] == "Fresh"

    @pytest.mark.asyncio
    async def test_a_hit_whose_id_is_not_arxiv_shaped_is_skipped(self, monkeypatch):
        stub_text_responses(
            monkeypatch,
            _feed("  <entry><id>http://example.com/nonsense</id><title>X</title></entry>\n"),
            provider=arxiv,
        )

        result = await arxiv.search_papers("anything")

        assert len(result["entries"]) == 1
        assert not list(cache.cache_dir(arxiv.NAMESPACE, "papers").glob("*.json"))


# ---------------------------------------------------------------------------
# The definitive "not found" shapes
# ---------------------------------------------------------------------------


class TestNotFoundShapes:
    """arXiv spells "definitively absent" four ways; all four cache one payload."""

    @pytest.mark.parametrize(
        ("shape", "response"),
        [
            # Valid feed body with 404: only the status check can classify it.
            ("http_404", (404, _feed(_search_entry("2301.99999v1")))),
            ("empty_feed", _feed(total="0")),
            ("error_entry", _feed(_ERROR_ENTRY)),
            ("http_400_error_entry", (400, _feed(_ERROR_ENTRY))),
        ],
    )
    @pytest.mark.asyncio
    async def test_each_shape_is_negative_cached_with_one_payload(
        self, monkeypatch, shape, response
    ):
        requests = stub_text_responses(monkeypatch, response, provider=arxiv)

        result = await arxiv.get_paper("2301.99999")

        assert result == {
            "error": "No paper found for arXiv ID: 2301.99999",
            "not_found": True,
        }, shape
        assert "404" not in result["error"]

        canonical = arxiv.canonical_arxiv_id("2301.99999")
        assert cache.get_negative(arxiv.NAMESPACE, "papers", canonical) == result

        again = await arxiv.get_paper("2301.99999")
        assert again == result
        assert "_expires_at" not in again
        assert len(requests) == 1, "second call must be served from the negative cache"


# ---------------------------------------------------------------------------
# The edge rejection: transient, never negative-cached
# ---------------------------------------------------------------------------


class TestEdgeRejection:
    """Regression: arXiv's edge refuses a request with 406 (empty body) or 403.
    Classified transient, never ``not_found`` and never negative-cached."""

    @pytest.mark.parametrize(
        ("status", "body"),
        [(406, ""), (403, "403 Forbidden")],
        ids=["406-empty", "403-forbidden"],
    )
    @pytest.mark.asyncio
    async def test_get_paper_edge_rejection_is_retryable_and_uncached(
        self, monkeypatch, status, body
    ):
        requests = stub_text_responses(monkeypatch, (status, body), provider=arxiv)

        result = await arxiv.get_paper("2301.99999")

        assert result["retryable"] is True
        assert "not_found" not in result
        assert not result["error"].endswith(": ")
        assert str(status) in result["error"]
        assert "retry" in result["error"].lower()
        canonical = arxiv.canonical_arxiv_id("2301.99999")
        assert cache.get_negative(arxiv.NAMESPACE, "papers", canonical) is None
        assert await arxiv.get_paper("2301.99999") == result
        assert len(requests) == 2

    @pytest.mark.parametrize(
        ("call", "entity"),
        [
            (lambda: arxiv.search_papers("ti:attention"), None),
            (lambda: arxiv.get_versions("2301.00001"), "versions"),
            (lambda: arxiv.get_html("2301.00001"), "html"),
        ],
        ids=["search_papers", "get_versions", "get_html"],
    )
    @pytest.mark.asyncio
    async def test_406_across_endpoints_is_retryable_and_uncached(self, monkeypatch, call, entity):
        stub_text_responses(monkeypatch, (406, ""), provider=arxiv)

        result = await call()

        assert result["retryable"] is True
        assert "406" in result["error"]
        if entity is not None:
            assert cache.get_negative(arxiv.NAMESPACE, entity, "2301.00001") is None


# ---------------------------------------------------------------------------
# download_pdf: metadata branches and direct-URL fallback
# ---------------------------------------------------------------------------


class TestDownloadPdfMetadataBranches:
    @pytest.mark.asyncio
    async def test_a_paper_with_no_pdf_link_is_a_definitive_failure(self, monkeypatch):
        """How a withdrawn paper presents: an Atom entry carrying no pdf link."""

        async def fake_get_paper(_id, **_kw):
            return {"id": "http://arxiv.org/abs/2301.00001v1", "links": []}

        monkeypatch.setattr(arxiv, "get_paper", fake_get_paper)

        result = await arxiv.download_pdf("2301.00001")

        assert result["retryable"] is False
        assert "2301.00001" in result["error"]
        assert protocol.is_definitive_failure(result)

        canonical = arxiv.canonical_arxiv_id("2301.00001")
        assert cache.get_negative(arxiv.NAMESPACE, "downloads", canonical) is not None

    @pytest.mark.asyncio
    async def test_a_transient_failure_on_both_hosts_is_not_negative_cached(self, monkeypatch):
        """A transient metadata failure must not be recorded as a download failure,
        even once the direct-URL fallback has failed transiently too."""
        monkeypatch.setattr(arxiv._throttle, "min_gap_seconds", 0.0)

        async def fake_get_paper(_id, **_kw):
            return {"error": "arXiv server error (HTTP 503).", "retryable": True}

        monkeypatch.setattr(arxiv, "get_paper", fake_get_paper)
        monkeypatch.setattr(
            clients, "get_client", lambda *a, **kw: streaming_client(503, b"busy", "text/plain")
        )

        result = await arxiv.download_pdf("2301.00001")

        assert result["retryable"] is True
        canonical = arxiv.canonical_arxiv_id("2301.00001")
        assert cache.get_negative(arxiv.NAMESPACE, "downloads", canonical) is None

    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.asyncio
    async def test_force_refresh_reaches_the_metadata_lookup(self, monkeypatch, force):
        """A forced re-download must not resolve its URL from the record it replaces."""
        seen: list[bool] = []

        async def fake_get_paper(_id, *, force_refresh=False):
            seen.append(force_refresh)
            return {"links": [{"title": "pdf", "href": "http://example.com/x.pdf"}]}

        monkeypatch.setattr(arxiv, "get_paper", fake_get_paper)
        monkeypatch.setattr(arxiv, "_request_slot", _passthrough_slot)
        install_stream(monkeypatch, mock_stream_response())

        result = await arxiv.download_pdf("2301.00001", force_refresh=force)

        assert "error" not in result
        assert seen == [force]


class TestDownloadPdfWithoutMetadata:
    """Regression: every download failed while the export API was rate-limiting.

    A transient metadata failure falls back to ``arxiv.org/pdf/<id>``; a
    definitive one still does not.
    """

    _PDF = b"%PDF-1.7 direct bytes"

    @staticmethod
    def _install(monkeypatch, metadata, *, pdf_status=200, pdf_body=_PDF):
        """Stub the metadata GET with ``metadata`` and the PDF host with a real streamed
        response. ``metadata`` is a response text, a bare status code, or an exception."""
        monkeypatch.setattr(arxiv._throttle, "min_gap_seconds", 0.0)
        monkeypatch.setattr(arxiv._throttle, "retry_attempts", 1)
        metadata_calls = [0]
        pdf_requests: list[httpx.Request] = []

        async def fake_throttled_get(url, **_kwargs):
            metadata_calls[0] += 1
            if isinstance(metadata, BaseException):
                raise metadata
            if isinstance(metadata, int):
                return httpx.Response(metadata, request=httpx.Request("GET", url))
            return httpx.Response(200, text=metadata, request=httpx.Request("GET", url))

        monkeypatch.setattr(arxiv, "_throttled_get", fake_throttled_get)
        monkeypatch.setattr(
            clients,
            "get_client",
            lambda *a, **kw: streaming_client(
                pdf_status, pdf_body, "application/pdf", requests=pdf_requests
            ),
        )
        return metadata_calls, pdf_requests

    @pytest.mark.parametrize(
        "metadata_failure",
        [
            429,
            406,
            403,
            httpx.ReadTimeout("metadata API timed out"),
        ],
        ids=["429", "406", "403", "timeout"],
    )
    @pytest.mark.asyncio
    async def test_a_transient_metadata_failure_falls_back_to_the_pdf_host(
        self, monkeypatch, metadata_failure
    ):
        metadata_calls, pdf_requests = self._install(monkeypatch, metadata_failure)

        result = await arxiv.download_pdf("2301.00001")

        assert "error" not in result, result
        assert result["cached"] is False
        assert metadata_calls[0] == 1
        assert [str(r.url) for r in pdf_requests] == ["https://arxiv.org/pdf/2301.00001"]
        assert arxiv.pdf_path("2301.00001").read_bytes() == self._PDF

        # The file is the positive entry: the next call is a cache hit, no request.
        again = await arxiv.download_pdf("2301.00001")
        assert again["cached"] is True
        assert len(pdf_requests) == 1

    @pytest.mark.asyncio
    async def test_a_403_on_both_hosts_is_not_negative_cached(self, monkeypatch):
        _, pdf_requests = self._install(monkeypatch, 403, pdf_status=403, pdf_body=b"")

        result = await arxiv.download_pdf("2301.00001")

        assert "error" in result
        assert len(pdf_requests) == 1
        canonical = arxiv.canonical_arxiv_id("2301.00001")
        assert cache.get_negative(arxiv.NAMESPACE, "downloads", canonical) is None

    @pytest.mark.parametrize(
        ("requested", "path"),
        [
            ("2301.00001v2", "2301.00001v2"),
            ("arXiv:2301.00001v2", "2301.00001v2"),
            # Case survives into the URL; only the cache key is folded.
            ("math.GT/0309136", "math.GT/0309136"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_fallback_url_keeps_the_version_and_case(self, monkeypatch, requested, path):
        _, pdf_requests = self._install(monkeypatch, 503)

        result = await arxiv.download_pdf(requested)

        assert "error" not in result, result
        assert [str(r.url) for r in pdf_requests] == [f"https://arxiv.org/pdf/{path}"]

    @pytest.mark.asyncio
    async def test_a_definitive_not_found_makes_no_fallback_request(self, monkeypatch):
        """How an invalid id presents: 200 with an ``api/errors`` entry."""
        _, pdf_requests = self._install(monkeypatch, _feed(_ERROR_ENTRY))

        result = await arxiv.download_pdf("2301.99999")

        assert result == {"error": "No paper found for arXiv ID: 2301.99999", "not_found": True}
        assert pdf_requests == []

    @pytest.mark.asyncio
    async def test_an_unclassified_metadata_error_makes_no_fallback_request(self, monkeypatch):
        """Only ``retryable: True`` means a retry might work; a bare 400 carries neither flag."""
        _, pdf_requests = self._install(monkeypatch, 400)

        result = await arxiv.download_pdf("2301.00001")

        assert "error" in result
        assert result.get("retryable") is not True
        assert pdf_requests == []

    @pytest.mark.asyncio
    async def test_an_id_outside_the_grammar_is_never_put_in_a_pdf_url(self, monkeypatch):
        _, pdf_requests = self._install(monkeypatch, 429)

        result = await arxiv.download_pdf("../../2301.00001")

        assert result["retryable"] is True
        assert pdf_requests == []

    @pytest.mark.asyncio
    async def test_a_fallback_404_is_negative_cached(self, monkeypatch):
        _, pdf_requests = self._install(monkeypatch, 429, pdf_status=404, pdf_body=b"")

        result = await arxiv.download_pdf("2301.00001")

        assert result["retryable"] is False
        canonical = arxiv.canonical_arxiv_id("2301.00001")
        assert cache.get_negative(arxiv.NAMESPACE, "downloads", canonical) == result
        assert len(pdf_requests) == 1

    @pytest.mark.asyncio
    async def test_a_metadata_success_uses_the_entry_pdf_link(self, monkeypatch):
        """The metadata-first path is unchanged: the entry's link, not the constructed URL."""
        entry = _search_entry("2301.00001v3").replace(
            "  </entry>",
            '    <link title="pdf" href="https://arxiv.org/pdf/2301.00001v3" rel="related"/>\n'
            "  </entry>",
        )
        metadata_calls, pdf_requests = self._install(monkeypatch, _feed(entry))

        result = await arxiv.download_pdf("2301.00001")

        assert "error" not in result, result
        assert metadata_calls[0] == 1
        assert [str(r.url) for r in pdf_requests] == ["https://arxiv.org/pdf/2301.00001v3"]


# ---------------------------------------------------------------------------
# get_papers_batch: one id_list request for many ids
# ---------------------------------------------------------------------------


class TestGetPapersBatch:
    @pytest.mark.asyncio
    async def test_many_ids_cost_one_request(self, monkeypatch):
        ids = [f"2301.{n:05d}" for n in range(20)]
        # Unordered, as arXiv answers: attribution is by id, not by position.
        feed = _feed(*(_search_entry(f"{i}v1") for i in reversed(ids)), total="20")
        requests = stub_text_responses(monkeypatch, feed, provider=arxiv)

        out = await arxiv.get_papers_batch(ids)

        assert len(requests) == 1
        assert dict(requests[0].url.params) == {"id_list": ",".join(ids), "max_results": "20"}
        assert list(out) == ids
        assert all(arxiv.id_from_entry(out[i]) == f"{i}v1" for i in ids)

    @pytest.mark.asyncio
    async def test_a_hit_serves_a_later_singleton_without_a_request(self, monkeypatch):
        requests = stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v2"), total="1"), provider=arxiv
        )

        await arxiv.get_papers_batch(["2301.00001"])
        paper = await arxiv.get_paper("2301.00001")

        assert arxiv.id_from_entry(paper) == "2301.00001v2"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_cached_ids_are_not_requested(self, monkeypatch):
        requests = stub_text_responses(
            monkeypatch,
            _feed(_search_entry("2301.00001v1"), total="1"),
            _feed(_search_entry("2301.00002v1"), total="1"),
            provider=arxiv,
        )

        await arxiv.get_papers_batch(["2301.00001"])
        out = await arxiv.get_papers_batch(["2301.00001", "2301.00002"])

        assert requests[1].url.params["id_list"] == "2301.00002"
        assert set(out) == {"2301.00001", "2301.00002"}

    @pytest.mark.asyncio
    async def test_force_refresh_requests_cached_ids_again(self, monkeypatch):
        requests = stub_text_responses(
            monkeypatch,
            _feed(_search_entry("2301.00001v1"), total="1"),
            _feed(_search_entry("2301.00001v2"), total="1"),
            provider=arxiv,
        )

        await arxiv.get_papers_batch(["2301.00001"])
        out = await arxiv.get_papers_batch(["2301.00001"], force_refresh=True)

        assert len(requests) == 2
        assert arxiv.id_from_entry(out["2301.00001"]) == "2301.00001v2"

    @pytest.mark.asyncio
    async def test_spellings_of_one_id_share_one_slot(self, monkeypatch):
        requests = stub_text_responses(
            monkeypatch, _feed(_search_entry("hep-th/9901001v3"), total="1"), provider=arxiv
        )

        out = await arxiv.get_papers_batch(["HEP-TH/9901001", "arXiv:hep-th/9901001"])

        assert requests[0].url.params["id_list"] == "hep-th/9901001"
        assert list(out) == ["hep-th/9901001"]

    @pytest.mark.asyncio
    async def test_a_bare_id_gets_the_newest_version_beside_an_older_request(self, monkeypatch):
        """arXiv returns both revisions; the older one must not answer "current"."""
        feed = _feed(
            _search_entry("1706.03762v1", "v1"), _search_entry("1706.03762v7", "v7"), total="2"
        )
        stub_text_responses(monkeypatch, feed, provider=arxiv)

        out = await arxiv.get_papers_batch(["1706.03762", "1706.03762v1"])

        assert out["1706.03762"]["title"] == "v7"
        assert out["1706.03762v1"]["title"] == "v1"

    @pytest.mark.asyncio
    async def test_one_entry_answering_two_keys_yields_two_records(self, monkeypatch):
        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v1"), total="1"), provider=arxiv
        )

        out = await arxiv.get_papers_batch(["2301.00001v1", "2301.00001"])

        assert out["2301.00001v1"] == out["2301.00001"]
        assert out["2301.00001v1"] is not out["2301.00001"]
        out["2301.00001"]["authors"].append({"name": "Interloper"})
        assert out["2301.00001v1"]["authors"] != out["2301.00001"]["authors"]

    @pytest.mark.asyncio
    async def test_an_omitted_id_is_negative_cached_when_the_feed_accounts_for_itself(
        self, monkeypatch
    ):
        stub_text_responses(
            monkeypatch, _feed(_search_entry("2301.00001v1"), total="1"), provider=arxiv
        )

        out = await arxiv.get_papers_batch(["2301.00001", "2301.99999"])

        expected = {"error": "No paper found for arXiv ID: 2301.99999", "not_found": True}
        assert out["2301.99999"] == expected
        assert cache.get_negative(arxiv.NAMESPACE, "papers", "2301.99999") == expected

    @pytest.mark.parametrize(
        "feed",
        [
            # totalResults says more matched than the page carries.
            _feed(_search_entry("2301.00001v1"), total="2"),
            # A record we did not ask for.
            _feed(_search_entry("2301.00001v1"), _search_entry("2399.00001v1"), total="2"),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_omitted_id_is_retryable_when_the_feed_does_not(self, monkeypatch, feed):
        stub_text_responses(monkeypatch, feed, provider=arxiv)

        out = await arxiv.get_papers_batch(["2301.00001", "2301.99999"])

        assert out["2301.99999"]["retryable"] is True
        assert "not_found" not in out["2301.99999"]
        assert cache.get_negative(arxiv.NAMESPACE, "papers", "2301.99999") is None

    @pytest.mark.asyncio
    async def test_a_rejected_chunk_falls_back_to_singletons(self, monkeypatch):
        """One id arXiv won't accept fails the whole id_list; only that id is not-found."""
        requests = stub_text_responses(
            monkeypatch,
            (400, _feed(_ERROR_ENTRY)),
            (200, _feed(_search_entry("2301.00001v1"), total="1")),
            (400, _feed(_ERROR_ENTRY)),
            provider=arxiv,
        )

        out = await arxiv.get_papers_batch(["2301.00001", "2301.00002"])

        assert [r.url.params.get("id_list") for r in requests] == [
            "2301.00001,2301.00002",
            "2301.00001",
            "2301.00002",
        ]
        assert arxiv.id_from_entry(out["2301.00001"]) == "2301.00001v1"
        assert out["2301.00002"]["not_found"] is True

    @pytest.mark.asyncio
    async def test_an_edge_rejected_chunk_falls_back_to_singletons(self, monkeypatch):
        """One id the edge won't resolve refuses the whole ``id_list``."""
        requests = stub_text_responses(
            monkeypatch,
            (406, ""),
            (200, _feed(_search_entry("2301.00001v1"), total="1")),
            (406, ""),
            provider=arxiv,
        )

        out = await arxiv.get_papers_batch(["2301.00001", "2301.99999"])

        assert [r.url.params.get("id_list") for r in requests] == [
            "2301.00001,2301.99999",
            "2301.00001",
            "2301.99999",
        ]
        assert arxiv.id_from_entry(out["2301.00001"]) == "2301.00001v1"
        assert out["2301.99999"]["retryable"] is True
        assert "not_found" not in out["2301.99999"]
        assert cache.get_negative(arxiv.NAMESPACE, "papers", "2301.99999") is None

    @pytest.mark.asyncio
    async def test_a_single_id_edge_rejection_is_not_refetched(self, monkeypatch):
        """Falling back for a lone id would repeat the request that was just refused."""
        requests = stub_text_responses(monkeypatch, (406, ""), provider=arxiv)

        out = await arxiv.get_papers_batch(["2301.99999"])

        assert [r.url.params.get("id_list") for r in requests] == ["2301.99999"]
        assert out["2301.99999"]["retryable"] is True

    @pytest.mark.asyncio
    async def test_a_500_carrying_the_error_entry_falls_back_to_singletons(self, monkeypatch):
        """Regression: one record that always 500s (hep-th/9901001v1) failed its whole chunk."""
        requests = stub_text_responses(
            monkeypatch,
            (500, _feed(_ERROR_ENTRY)),
            (500, _feed(_ERROR_ENTRY)),
            (200, _feed(_search_entry("2301.00001v1"), total="1")),
            provider=arxiv,
        )

        out = await arxiv.get_papers_batch(["hep-th/9901001v1", "2301.00001"])

        assert [r.url.params.get("id_list") for r in requests] == [
            "hep-th/9901001v1,2301.00001",
            "hep-th/9901001v1",
            "2301.00001",
        ]
        assert arxiv.id_from_entry(out["2301.00001"]) == "2301.00001v1"
        assert out["hep-th/9901001v1"]["retryable"] is True
        assert cache.get_negative(arxiv.NAMESPACE, "papers", "hep-th/9901001v1") is None

    @pytest.mark.asyncio
    async def test_a_single_id_500_is_not_refetched(self, monkeypatch):
        """Falling back for a lone id would repeat the same request."""
        requests = stub_text_responses(monkeypatch, (500, _feed(_ERROR_ENTRY)), provider=arxiv)

        out = await arxiv.get_papers_batch(["hep-th/9901001v1"])

        assert len(requests) == 1
        assert out["hep-th/9901001v1"]["retryable"] is True

    @pytest.mark.asyncio
    async def test_a_transient_failure_contaminates_the_chunk_uncached(self, monkeypatch):
        stub_text_responses(monkeypatch, (503, ""), provider=arxiv)

        out = await arxiv.get_papers_batch(["2301.00001", "2301.00002"])

        assert all(out[c]["retryable"] is True for c in out)
        assert out["2301.00001"] is not out["2301.00002"]
        assert cache.get_negative(arxiv.NAMESPACE, "papers", "2301.00001") is None

    @pytest.mark.asyncio
    async def test_misses_are_chunked(self, monkeypatch):
        monkeypatch.setattr(arxiv, "_BATCH_CHUNK_SIZE", 2)
        requests = stub_text_responses(
            monkeypatch,
            (200, _feed(_search_entry("2301.00001v1"), _search_entry("2301.00002v1"), total="2")),
            (200, _feed(_search_entry("2301.00003v1"), total="1")),
            provider=arxiv,
        )

        out = await arxiv.get_papers_batch(["2301.00001", "2301.00002", "2301.00003"])

        assert [r.url.params["id_list"] for r in requests] == [
            "2301.00001,2301.00002",
            "2301.00003",
        ]
        assert all("error" not in p for p in out.values())


# ---------------------------------------------------------------------------
# get_versions: license and revision history from OAI-PMH arXivRaw
# ---------------------------------------------------------------------------


def _oai_record(arxiv_id="1706.03762", *, license_url=None, versions=2):
    """An OAI-PMH GetRecord body in arXivRaw form, as oaipmh.arxiv.org serves it."""
    version_xml = "".join(
        f'<version version="v{n}"><date>Mon, 12 Jun 2017 17:5{n}:34 GMT</date>'
        f"<size>11{n}kb</size><source_type>D</source_type></version>"
        for n in range(1, versions + 1)
    )
    license_xml = f"<license>{license_url}</license>" if license_url else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        "<GetRecord><record><header><identifier>oai:arXiv.org:"
        f"{arxiv_id}</identifier></header><metadata>"
        '<arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/">'
        f"<id>{arxiv_id}</id><submitter>Llion Jones</submitter>{version_xml}"
        f"<title>Attention Is All You Need</title>{license_xml}"
        "</arXivRaw></metadata></record></GetRecord></OAI-PMH>"
    )


def _oai_error(code):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
        f"<error code='{code}'>The value of the identifier argument is unknown.</error>"
        "</OAI-PMH>"
    )


class TestGetVersions:
    _NONEXCLUSIVE = "http://arxiv.org/licenses/nonexclusive-distrib/1.0/"

    @pytest.mark.asyncio
    async def test_the_record_parses_license_submitter_and_versions(self, monkeypatch):
        stub_text_responses(
            monkeypatch, _oai_record(license_url=self._NONEXCLUSIVE), provider=arxiv
        )

        result = await arxiv.get_versions("1706.03762")

        assert result == {
            "arxiv_id": "1706.03762",
            "submitter": "Llion Jones",
            "license": self._NONEXCLUSIVE,
            "versions": [
                {"version": "v1", "date": "2017-06-12T17:51:34Z", "size": "111kb"},
                {"version": "v2", "date": "2017-06-12T17:52:34Z", "size": "112kb"},
            ],
        }

    @pytest.mark.asyncio
    async def test_a_record_without_a_license_reads_as_none(self, monkeypatch):
        stub_text_responses(monkeypatch, _oai_record("hep-th/9901001"), provider=arxiv)

        result = await arxiv.get_versions("hep-th/9901001")

        assert result["license"] is None
        assert len(result["versions"]) == 2

    @pytest.mark.asyncio
    async def test_every_revision_shares_one_bare_request_and_entry(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _oai_record(), provider=arxiv)

        await arxiv.get_versions("arXiv:1706.03762v3")
        await arxiv.get_versions("1706.03762")

        assert len(requests) == 1
        assert dict(requests[0].url.params) == {
            "verb": "GetRecord",
            "identifier": "oai:arXiv.org:1706.03762",
            "metadataPrefix": "arXivRaw",
        }

    @pytest.mark.asyncio
    async def test_the_positive_entry_lives_a_day_not_fourteen(self, monkeypatch):
        stub_text_responses(monkeypatch, _oai_record(), provider=arxiv)
        ttls: list[float] = []
        real = cache.cached_lookup

        async def spy(**kwargs):
            ttls.append(kwargs["positive_ttl"])
            return await real(**kwargs)

        monkeypatch.setattr(cache, "cached_lookup", spy)

        await arxiv.get_versions("1706.03762")

        assert ttls == [arxiv._VERSIONS_TTL_SECONDS]
        assert arxiv._VERSIONS_TTL_SECONDS < arxiv._POSITIVE_TTL_SECONDS

    @pytest.mark.asyncio
    async def test_id_does_not_exist_is_negative_cached(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _oai_error("idDoesNotExist"), provider=arxiv)

        result = await arxiv.get_versions("2301.99999")

        assert result == {"error": "No paper found for arXiv ID: 2301.99999", "not_found": True}
        assert cache.get_negative(arxiv.NAMESPACE, "versions", "2301.99999") == result
        assert await arxiv.get_versions("2301.99999") == result
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_another_oai_error_is_definitive_but_uncached(self, monkeypatch):
        stub_text_responses(monkeypatch, _oai_error("badArgument"), provider=arxiv)

        result = await arxiv.get_versions("2301.00001")

        assert result["retryable"] is False
        assert "badArgument" in result["error"]
        assert cache.get_negative(arxiv.NAMESPACE, "versions", "2301.00001") is None

    @pytest.mark.parametrize(
        "body",
        [
            "<OAI-PMH><GetRec",
            '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><GetRecord/></OAI-PMH>',
        ],
    )
    @pytest.mark.asyncio
    async def test_a_garbled_or_wrong_shape_body_is_transient(self, monkeypatch, body):
        stub_text_responses(monkeypatch, body, provider=arxiv)

        result = await arxiv.get_versions("2301.00001")

        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_an_id_outside_the_grammar_makes_no_request(self, monkeypatch):
        stub_no_network(monkeypatch, provider=arxiv)

        result = await arxiv.get_versions("../../2301.00001")

        assert result["not_found"] is True


# ---------------------------------------------------------------------------
# get_html: arXiv's LaTeXML rendering
# ---------------------------------------------------------------------------

_RENDERING = '<html><body><article class="ltx_document"><h1>T</h1></article></body></html>'


class TestGetHtml:
    @pytest.mark.asyncio
    async def test_a_rendering_is_returned_from_the_versioned_url(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, _RENDERING, provider=arxiv)

        result = await arxiv.get_html("arXiv:1706.03762v7")

        assert result == {"markup": _RENDERING}
        assert [str(r.url) for r in requests] == ["https://arxiv.org/html/1706.03762v7"]

    @pytest.mark.asyncio
    async def test_a_404_is_negative_cached(self, monkeypatch):
        """arXiv's "No HTML for …" page: non-LaTeX source or a failed conversion."""
        requests = stub_text_responses(
            monkeypatch, (404, "<html>No HTML for '2401.00005'</html>"), provider=arxiv
        )

        result = await arxiv.get_html("2401.00005")

        expected = {"error": "No HTML rendering for arXiv ID: 2401.00005", "not_found": True}
        assert result == expected
        assert cache.get_negative(arxiv.NAMESPACE, "html", "2401.00005") == expected
        assert await arxiv.get_html("2401.00005") == expected
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_force_refresh_asks_again_after_a_404(self, monkeypatch):
        requests = stub_text_responses(monkeypatch, (404, ""), (200, _RENDERING), provider=arxiv)

        await arxiv.get_html("2401.00005")
        result = await arxiv.get_html("2401.00005", force_refresh=True)

        assert result == {"markup": _RENDERING}
        assert len(requests) == 2

    @pytest.mark.asyncio
    async def test_a_200_that_is_not_a_rendering_is_transient_and_uncached(self, monkeypatch):
        stub_text_responses(monkeypatch, "<html>Service maintenance</html>", provider=arxiv)

        result = await arxiv.get_html("1706.03762")

        assert result["retryable"] is True
        assert cache.get_negative(arxiv.NAMESPACE, "html", "1706.03762") is None

    @pytest.mark.asyncio
    async def test_a_transport_failure_is_retryable(self, monkeypatch):
        stub_text_responses(monkeypatch, (503, ""), provider=arxiv)

        assert (await arxiv.get_html("1706.03762"))["retryable"] is True

    @pytest.mark.asyncio
    async def test_a_body_past_the_byte_cap_is_refused(self, monkeypatch):
        monkeypatch.setenv("MAX_PDF_BYTES", "10")
        stub_text_responses(monkeypatch, _RENDERING, provider=arxiv)

        result = await arxiv.get_html("1706.03762")

        assert result["retryable"] is False
        assert result["max_bytes"] == 10

    @pytest.mark.asyncio
    async def test_an_id_outside_the_grammar_makes_no_request(self, monkeypatch):
        stub_no_network(monkeypatch, provider=arxiv)

        result = await arxiv.get_html("../../2301.00001")

        assert result["not_found"] is True
