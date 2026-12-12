"""Unit tests for the Wikipedia MCP tools (search_wikipedia, get_wikipedia_summary)."""

import pytest

from academic_tools_mcp.providers import wikipedia
from academic_tools_mcp.tools import wikipedia as wiki_tools
from tests.helpers.provider_fakes import stub_async


class TestWikipediaTools:
    @pytest.mark.asyncio
    async def test_search_reports_result_count_alongside_the_hits(self, monkeypatch):
        stub_async(
            monkeypatch,
            wikipedia,
            "search",
            {
                "results": [
                    {"title": "Photosynthesis", "url": "https://en.wikipedia.org/x", "snippet": "s"}
                ],
                "total_results": 42,
                "did_you_mean": None,
            },
        )

        result = await wiki_tools.search_wikipedia("photosynthesis")

        assert result["query"] == "photosynthesis"
        assert result["total_results"] == 42
        assert result["result_count"] == 1
        assert result["results"][0]["title"] == "Photosynthesis"

    @pytest.mark.asyncio
    async def test_search_folds_an_unknown_total_to_an_int(self, monkeypatch):
        stub_async(
            monkeypatch,
            wikipedia,
            "search",
            {"results": [], "total_results": None, "did_you_mean": None},
        )

        assert (await wiki_tools.search_wikipedia("x"))["total_results"] == 0

    @pytest.mark.asyncio
    async def test_search_surfaces_the_spelling_correction(self, monkeypatch):
        stub_async(
            monkeypatch,
            wikipedia,
            "search",
            {"results": [], "total_results": 0, "did_you_mean": "photosynthesis"},
        )

        result = await wiki_tools.search_wikipedia("photosynthisis")

        assert result["did_you_mean"] == "photosynthesis"
        assert "suggestion" not in result

    @pytest.mark.asyncio
    async def test_search_threads_the_limit_at_both_bounds(self, monkeypatch):
        calls = stub_async(monkeypatch, wikipedia, "search", {"results": []})

        await wiki_tools.search_wikipedia("x", limit=1)
        await wiki_tools.search_wikipedia("x", limit=wikipedia.MAX_SEARCH_LIMIT)
        assert [kw["limit"] for _, kw in calls] == [1, wikipedia.MAX_SEARCH_LIMIT]

    @pytest.mark.asyncio
    async def test_summary_passes_the_provider_payload_through(self, monkeypatch):
        payload = {
            "title": "Photosynthesis",
            "description": "Biological process",
            "extract": "A process used by plants.",
            "url": "https://en.wikipedia.org/wiki/Photosynthesis",
            "type": "standard",
            "pageid": 24544,
        }
        stub_async(monkeypatch, wikipedia, "get_summary", payload)

        assert await wiki_tools.get_wikipedia_summary("Photosynthesis") == payload

    @pytest.mark.asyncio
    async def test_summary_surfaces_a_disambiguation_page_as_such(self, monkeypatch):
        stub_async(
            monkeypatch,
            wikipedia,
            "get_summary",
            {"title": "Mercury", "type": "disambiguation", "extract": "May refer to..."},
        )

        result = await wiki_tools.get_wikipedia_summary("Mercury")

        assert result["type"] == "disambiguation"
