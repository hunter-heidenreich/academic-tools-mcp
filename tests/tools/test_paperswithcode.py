"""Tests for the Papers with Code tools in ``tools/paperswithcode.py``.

The provider is patched at the module object, so these cover the tool layer only:
slices, envelopes, suggestions and bounds.
"""

import inspect
import re
from typing import Any

import pytest

from academic_tools_mcp.providers import openalex, paperswithcode
from academic_tools_mcp.tools import paperswithcode as catalog, paperswithcode as pwc_tools
from tests.helpers.provider_fakes import stub_async

_RECORD: dict[str, Any] = {
    "pwc_id": "755",
    "arxiv_id": "1706.03762",
    "title": "Attention Is All You Need",
    "published": "2017-06-12",
    "tldr": "Transformers.",
    "authors": [
        {"name": "Ashish Vaswani", "hf_username": "essentialite"},
        {"name": "Noam Shazeer", "hf_username": None},
    ],
    "conference": "NeurIPS 2017",
    "conference_url": None,
    "conference_award": None,
    "has_official_implementation": True,
    "repository_count": 4,
    "repositories": [
        {"url": "u-few", "owner": None, "name": None, "stars": 5, "is_official": False},
        {"url": "u-none", "owner": None, "name": None, "stars": None, "is_official": False},
        {"url": "u-many", "owner": None, "name": None, "stars": 900, "is_official": False},
        {"url": "u-official", "owner": None, "name": None, "stars": 1, "is_official": True},
    ],
    "project_pages": [],
    "hf_models": [],
    "hf_datasets": [],
    "hf_spaces": [],
    "hf_artifact_counts": {"models": None, "datasets": None, "spaces": None},
    "tasks": [{"name": "Machine Translation", "slug": "machine-translation"}],
    "methods": [],
    "introduced_benchmarks": [],
    "introduced_frameworks": [],
    "leaderboard_ranks": [],
    "organizations": [],
    "predecessors": [],
    "successors": [],
}

_ROW = {
    "model": "Transformer",
    "task": "MT",
    "task_slug": "mt",
    "benchmark": "WMT14",
    "benchmark_slug": "wmt14",
    "metrics": {"BLEU": 28.4},
    "best_metric": "BLEU",
    "rank": 1,
    "num_parameters": None,
    "is_open": True,
    "uses_additional_data": False,
    "harness": None,
    "evaluated_on": None,
    "paper_title": "Attention Is All You Need",
    "paper_arxiv_id": "1706.03762",
    "code_url": None,
    "hf_model_url": None,
    "source_url": None,
}


@pytest.fixture(autouse=True)
def _stub_openalex_work(monkeypatch):
    stub_async(monkeypatch, openalex, "get_work", {"error": "not found", "not_found": True})


def _patch_paper(monkeypatch, result):
    return stub_async(monkeypatch, paperswithcode, "get_paper", result)


class TestGetPaperCode:
    @pytest.mark.asyncio
    async def test_ranks_official_first_then_stars_and_truncates(self, monkeypatch):
        _patch_paper(monkeypatch, _RECORD)

        result = await pwc_tools.get_paper_code("arXiv:1706.03762v7", max_repositories=3)

        assert [r["url"] for r in result["repositories"]] == ["u-official", "u-many", "u-few"]
        assert result["repositories_truncated"] is True
        assert result["repository_count"] == 4
        assert result["arxiv_id"] == "1706.03762"
        assert result["pwc_url"] == "https://paperswithcode.co/paper/1706.03762"

    @pytest.mark.asyncio
    async def test_upstream_total_beyond_the_list_still_reads_truncated(self, monkeypatch):
        _patch_paper(monkeypatch, {**_RECORD, "repository_count": 595})

        result = await pwc_tools.get_paper_code("1706.03762", max_repositories=50)

        assert len(result["repositories"]) == 4
        assert result["repositories_truncated"] is True

    @pytest.mark.asyncio
    async def test_a_missing_total_falls_back_to_the_list(self, monkeypatch):
        _patch_paper(monkeypatch, {**_RECORD, "repository_count": None})

        result = await pwc_tools.get_paper_code("1706.03762", max_repositories=50)

        assert result["repository_count"] == 4
        assert result["repositories_truncated"] is False

    @pytest.mark.asyncio
    async def test_a_doi_gets_the_arxiv_suggestion(self, monkeypatch):
        result = await pwc_tools.get_paper_code("10.1234/example")

        assert result["not_found"] is True
        assert "get_paper_metadata" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_an_uncatalogued_paper_points_at_search(self, monkeypatch):
        _patch_paper(monkeypatch, {"error": "none", "not_found": True})

        result = await pwc_tools.get_paper_code("2301.00001")

        assert "search_paperswithcode" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_rate_limit_says_stop_calling(self, monkeypatch):
        _patch_paper(monkeypatch, {"error": "429", "retryable": True, "retry_after_seconds": 30})

        result = await pwc_tools.get_paper_code("1706.03762")

        assert "retry_after_seconds" in result["suggestion"]


class TestGetPaperCatalog:
    @pytest.mark.asyncio
    async def test_hf_authors_keeps_only_linked_accounts(self, monkeypatch):
        _patch_paper(monkeypatch, _RECORD)

        result = await pwc_tools.get_paper_catalog("1706.03762")

        assert result["hf_authors"] == [{"name": "Ashish Vaswani", "hf_username": "essentialite"}]
        assert "repositories" not in result


class TestPagedTools:
    @pytest.mark.asyncio
    async def test_paper_evaluations_drop_the_redundant_paper_fields(self, monkeypatch):
        _patch_paper(monkeypatch, _RECORD)
        eval_calls = stub_async(
            monkeypatch,
            paperswithcode,
            "get_paper_evaluations",
            {"total_results": 3, "next_page": 2, "evaluations": [_ROW]},
        )

        result = await pwc_tools.get_paper_evaluations("1706.03762", page=1, page_size=1)

        assert eval_calls[0][0][0]["pwc_id"] == "755"
        assert result["has_more"] is True and result["total_results"] == 3
        assert "paper_title" not in result["evaluations"][0]
        assert result["evaluations"][0]["benchmark"] == "WMT14"

    @pytest.mark.asyncio
    async def test_leaderboard_drops_the_redundant_benchmark_fields(self, monkeypatch):
        stub_async(
            monkeypatch,
            paperswithcode,
            "get_leaderboard",
            {
                "benchmark": {"name": "WMT14"},
                "total_results": None,
                "next_page": None,
                "evaluations": [_ROW],
            },
        )

        result = await pwc_tools.get_benchmark_leaderboard("wmt14")

        assert result["total_results"] == 0 and result["has_more"] is False
        assert "benchmark" not in result["evaluations"][0]
        assert result["evaluations"][0]["paper_arxiv_id"] == "1706.03762"

    @pytest.mark.asyncio
    async def test_search_envelope(self, monkeypatch):
        stub_async(
            monkeypatch,
            paperswithcode,
            "search",
            {"next_page": 2, "results": [{"title": "Hit"}]},
        )

        result = await pwc_tools.search_paperswithcode("attention")

        assert result == {
            "page": 1,
            "result_count": 1,
            "has_more": True,
            "results": [{"title": "Hit"}],
        }

    @pytest.mark.asyncio
    async def test_task_not_found_suggests_the_catalog(self, monkeypatch):
        stub_async(monkeypatch, paperswithcode, "get_task", {"error": "none", "not_found": True})

        result = await pwc_tools.get_pwc_task("nope")

        assert "get_paper_catalog" in result["suggestion"]


class TestSuggestionsCoverEveryVerdict:
    """`_suggest`'s four branches, two of which nothing reached.

    The advice is the branch: a transient failure and a rejected request need
    opposite actions, so one falling through to the other's wording is a real bug
    that no assertion on `error` would catch.
    """

    @pytest.mark.asyncio
    async def test_a_transient_failure_without_a_retry_after_says_retry(self, monkeypatch):
        _patch_paper(monkeypatch, {"error": "503", "retryable": True})

        result = await pwc_tools.get_paper_code("1706.03762")

        assert "retry shortly" in result["suggestion"]
        assert "retry_after_seconds" not in result["suggestion"]

    @pytest.mark.asyncio
    async def test_an_unclassified_refusal_blames_the_arguments(self, monkeypatch):
        _patch_paper(monkeypatch, {"error": "400 Bad Request"})

        result = await pwc_tools.get_paper_code("1706.03762")

        assert "rejected the request" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_the_suggestion_survives_the_return_from_paper(self, monkeypatch):
        """`_paper` used to drop `_suggest`'s return and rely on in-place mutation.

        Every Papers with Code paper tool promises `{error, suggestion}`, so the three
        are checked together: a pure `enrich_error` would empty all of them at once.
        """
        _patch_paper(monkeypatch, {"error": "none", "not_found": True})

        for tool in (pwc_tools.get_paper_code, pwc_tools.get_paper_catalog):
            assert "suggestion" in await tool("1706.03762")


class TestCatalogForceRefreshThreading:
    """`force_refresh` reaches the paper record on every tool that reads one.

    `get_paper_evaluations` used to hardcode `False`, so a caller busting the cache
    still read `pwc_id` out of a stale record.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, False])
    async def test_paper_tools_thread_the_flag(self, monkeypatch, flag):
        calls = _patch_paper(monkeypatch, _RECORD)

        await pwc_tools.get_paper_code("1706.03762", force_refresh=flag)
        await pwc_tools.get_paper_catalog("1706.03762", force_refresh=flag)

        assert [kw["force_refresh"] for _, kw in calls] == [flag, flag]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, False])
    async def test_evaluations_threads_it_to_both_calls(self, monkeypatch, flag):
        paper_calls = _patch_paper(monkeypatch, _RECORD)
        eval_calls = stub_async(
            monkeypatch,
            paperswithcode,
            "get_paper_evaluations",
            {"total_results": 1, "next_page": None, "evaluations": []},
        )

        await pwc_tools.get_paper_evaluations("1706.03762", force_refresh=flag)

        assert [kw["force_refresh"] for _, kw in paper_calls] == [flag]
        assert [kw["force_refresh"] for _, kw in eval_calls] == [flag]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, False])
    async def test_leaderboard_threads_the_flag(self, monkeypatch, flag):
        calls = stub_async(
            monkeypatch,
            paperswithcode,
            "get_leaderboard",
            {
                "benchmark": {"name": "WMT14"},
                "total_results": 1,
                "next_page": None,
                "evaluations": [],
            },
        )

        await pwc_tools.get_benchmark_leaderboard("wmt14", force_refresh=flag)

        assert [kw["force_refresh"] for _, kw in calls] == [flag]


class TestCatalogNonArxivResolution:
    """DOIs, PMIDs, and OpenAlex work IDs resolve to their arXiv ID via OpenAlex."""

    @pytest.mark.asyncio
    async def test_published_doi_resolves_to_arxiv_id_across_all_three_tools(self, monkeypatch):
        oa_calls = stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {
                "id": "https://openalex.org/W2963403868",
                "doi": "https://doi.org/10.5555/3295222.3295349",
                "ids": {"arxiv": "https://arxiv.org/abs/1706.03762v2"},
            },
        )
        pwc_calls = _patch_paper(monkeypatch, _RECORD)
        stub_async(
            monkeypatch,
            paperswithcode,
            "get_paper_evaluations",
            {"total_results": 1, "next_page": None, "evaluations": [_ROW]},
        )

        code = await pwc_tools.get_paper_code("10.5555/3295222.3295349")
        cat = await pwc_tools.get_paper_catalog("10.5555/3295222.3295349")
        evals = await pwc_tools.get_paper_evaluations("10.5555/3295222.3295349")

        assert all(args[0] == "10.5555/3295222.3295349" for args, _ in oa_calls)
        assert [args[0] for args, _ in pwc_calls] == ["1706.03762", "1706.03762", "1706.03762"]
        assert code["arxiv_id"] == "1706.03762"
        assert cat["arxiv_id"] == "1706.03762"
        assert evals["arxiv_id"] == "1706.03762"

    @pytest.mark.asyncio
    async def test_published_doi_resolves_from_location_preserving_old_archive_case(
        self, monkeypatch
    ):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {
                "id": "https://openalex.org/W1",
                "doi": "https://doi.org/10.1090/jams/1",
                "locations": [{"landing_page_url": "https://arxiv.org/abs/math.GT/0309136v1"}],
            },
        )
        pwc_calls = _patch_paper(monkeypatch, {**_RECORD, "arxiv_id": "math.GT/0309136"})

        result = await pwc_tools.get_paper_code("10.1090/jams/1")

        assert [args[0] for args, _ in pwc_calls] == ["math.GT/0309136"]
        assert result["arxiv_id"] == "math.gt/0309136"

    @pytest.mark.asyncio
    async def test_pmid_and_work_id_resolve_through_openalex(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": "10.48550/arxiv.1706.03762", "openalex_id": "https://openalex.org/W1"},
        )
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": None, "openalex_id": "https://openalex.org/W2963403868"},
        )
        oa_calls = stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {
                "id": "https://openalex.org/W2963403868",
                "doi": None,
                "best_oa_location": {"pdf_url": "https://arxiv.org/pdf/1706.03762v5.pdf"},
            },
        )
        pwc_calls = _patch_paper(monkeypatch, _RECORD)

        by_pmid = await pwc_tools.get_paper_code("pmid:20079334")
        by_work = await pwc_tools.get_paper_catalog("W2963403868", force_refresh=True)

        assert by_pmid["arxiv_id"] == "1706.03762"
        assert by_work["arxiv_id"] == "1706.03762"
        assert [args[0] for args, _ in pwc_calls] == ["10.48550/arxiv.1706.03762", "1706.03762"]
        assert [kw["force_refresh"] for _, kw in oa_calls] == [False]

    @pytest.mark.asyncio
    async def test_doi_without_arxiv_id_in_openalex_returns_not_arxiv_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1038/nature12373"},
        )

        result = await pwc_tools.get_paper_code("10.1038/nature12373")

        assert result["not_found"] is True
        assert "get_paper_metadata" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_transient_openalex_error_forwards_retryable_with_suggestion(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_work", {"error": "503", "retryable": True})

        result = await pwc_tools.get_paper_code("10.5555/3295222.3295349")

        assert result["retryable"] is True
        assert "get_paper_metadata" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_pmid_trade_error_returns_without_calling_pwc(self, monkeypatch):
        stub_async(monkeypatch, openalex, "resolve_pmid", {"error": "503", "retryable": True})

        result = await pwc_tools.get_paper_code("pmid:20079334")

        assert result["retryable"] is True
        assert "pubmed.ncbi.nlm.nih.gov" in result["suggestion"]


_TOOLS = (
    catalog.get_paper_code,
    catalog.get_paper_catalog,
    catalog.get_paper_evaluations,
    catalog.get_pwc_task,
    catalog.get_benchmark_leaderboard,
    catalog.search_paperswithcode,
)


@pytest.mark.parametrize("tool", _TOOLS, ids=lambda t: t.__name__)
def test_bounds_bind_to_the_provider_constants(tool):
    checked = 0
    signature = inspect.signature(tool)
    for name, param in signature.parameters.items():
        for meta in getattr(param.annotation, "__metadata__", ()):
            le = next((m.le for m in getattr(meta, "metadata", ()) if getattr(m, "le", None)), None)
            if le is None:
                continue
            expected = {
                "page": paperswithcode.MAX_PAGE,
                "page_size": paperswithcode.MAX_PAGE_SIZE,
                "max_repositories": paperswithcode.MAX_REPOSITORIES,
            }[name]
            assert le == expected, name
            checked += 1
    # get_pwc_task and get_paper_catalog take no bounded parameter.
    assert checked or tool in (catalog.get_pwc_task, catalog.get_paper_catalog)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_paper_code", "get_paper_catalog"])
async def test_every_returned_key_is_named_in_the_docstring(monkeypatch, name):
    _patch_paper(monkeypatch, _RECORD)
    tool = getattr(catalog, name)

    result = await tool("1706.03762")

    doc = inspect.getdoc(tool) or ""
    for key in result:
        assert re.search(rf"\b{re.escape(key)}\b", doc), f"{name} returns undocumented {key}"
