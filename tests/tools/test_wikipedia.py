"""Unit tests for the Wikipedia MCP tools (search_wikipedia, get_wikipedia_summary)."""

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import wikipedia


class TestWikipediaTools:
    @pytest.mark.asyncio
    async def test_search_reports_result_count_alongside_the_hits(self, monkeypatch):
        # Every search-list tool reports result_count = len(results), and
        # total_results is MediaWiki's own count — a larger one means more exist.
        async def fake_search(query, limit=5):
            return {
                "results": [
                    {"title": "Photosynthesis", "url": "https://en.wikipedia.org/x", "snippet": "s"}
                ],
                "total_results": 42,
                "did_you_mean": None,
            }

        monkeypatch.setattr(wikipedia, "search", fake_search)

        result = await server.search_wikipedia("photosynthesis")

        assert result["query"] == "photosynthesis"
        assert result["total_results"] == 42
        assert result["result_count"] == 1
        assert result["results"][0]["title"] == "Photosynthesis"

    @pytest.mark.asyncio
    async def test_search_folds_an_unknown_total_to_an_int(self, monkeypatch):
        """`total_results` means the same thing on every tool that reports it, so a
        provider `None` cannot reach the agent as a second spelling of zero."""

        async def fake_search(query, limit=5):
            return {"results": [], "total_results": None, "did_you_mean": None}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        assert (await server.search_wikipedia("x"))["total_results"] == 0

    @pytest.mark.asyncio
    async def test_search_surfaces_the_spelling_correction(self, monkeypatch):
        """`did_you_mean`, not `suggestion`: enrich_error owns that key on the error
        branch, and one name meaning two things is a fork an agent cannot see."""

        async def fake_search(query, limit=5):
            return {"results": [], "total_results": 0, "did_you_mean": "photosynthesis"}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        result = await server.search_wikipedia("photosynthisis")

        assert result["did_you_mean"] == "photosynthesis"
        assert "suggestion" not in result

    @pytest.mark.asyncio
    async def test_a_refused_query_is_told_to_rewrite_not_retry(self, monkeypatch):
        async def fake_search(query, limit=5):
            return {"error": "Wikipedia rejected the search query: badvalue", "retryable": False}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        result = await server.search_wikipedia("x")

        assert "Rewrite" in result["suggestion"]
        assert "retry" not in result["suggestion"].lower()

    @pytest.mark.asyncio
    async def test_search_passes_the_limit_through(self, monkeypatch):
        seen: dict[str, int] = {}

        async def fake_search(query, limit=5):
            seen["limit"] = limit
            return {"results": []}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        result = await server.search_wikipedia("x", limit=3)

        assert seen["limit"] == 3
        assert result["result_count"] == 0

    @pytest.mark.asyncio
    async def test_search_threads_the_limit_at_both_bounds(self, monkeypatch):
        seen = []

        async def fake_search(query, limit=5):
            seen.append(limit)
            return {"results": []}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        await server.search_wikipedia("x", limit=1)
        await server.search_wikipedia("x", limit=wikipedia.MAX_SEARCH_LIMIT)
        assert seen == [1, wikipedia.MAX_SEARCH_LIMIT]

    @pytest.mark.asyncio
    async def test_search_error_gains_a_recovery_suggestion(self, monkeypatch):
        async def fake_search(query, limit=5):
            return {"error": "Wikipedia rate limit (HTTP 429)."}

        monkeypatch.setattr(wikipedia, "search", fake_search)

        result = await server.search_wikipedia("x")

        assert "error" in result
        assert "retry" in result["suggestion"]
        assert "result_count" not in result

    @pytest.mark.asyncio
    async def test_summary_passes_the_provider_payload_through(self, monkeypatch):
        # This tool deliberately does not slice: the provider already returns
        # a lean record, so re-shaping here would be a second place to drift.
        payload = {
            "title": "Photosynthesis",
            "description": "Biological process",
            "extract": "A process used by plants.",
            "url": "https://en.wikipedia.org/wiki/Photosynthesis",
            "type": "standard",
            "pageid": 24544,
        }

        async def fake_summary(title, *, force_refresh=False):
            return dict(payload)

        monkeypatch.setattr(wikipedia, "get_summary", fake_summary)

        assert await server.get_wikipedia_summary("Photosynthesis") == payload

    @pytest.mark.asyncio
    async def test_summary_surfaces_a_disambiguation_page_as_such(self, monkeypatch):
        # `type` is how an agent tells "here is the article" from "pick one of
        # these", so it must survive the tool boundary.
        async def fake_summary(title, *, force_refresh=False):
            return {"title": "Mercury", "type": "disambiguation", "extract": "May refer to..."}

        monkeypatch.setattr(wikipedia, "get_summary", fake_summary)

        result = await server.get_wikipedia_summary("Mercury")

        assert result["type"] == "disambiguation"

    @pytest.mark.asyncio
    async def test_summary_error_points_at_the_search_tool(self, monkeypatch):
        async def fake_summary(title, *, force_refresh=False):
            return {"error": "No Wikipedia page found for: Xyzzy", "not_found": True}

        monkeypatch.setattr(wikipedia, "get_summary", fake_summary)

        result = await server.get_wikipedia_summary("Xyzzy")

        assert result["not_found"] is True
        assert "search_wikipedia" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_summary_threads_force_refresh(self, monkeypatch):
        seen: dict[str, bool] = {}

        async def fake_summary(title, *, force_refresh=False):
            seen["force_refresh"] = force_refresh
            return {"title": title}

        monkeypatch.setattr(wikipedia, "get_summary", fake_summary)

        await server.get_wikipedia_summary("Photosynthesis", force_refresh=True)

        assert seen["force_refresh"] is True
