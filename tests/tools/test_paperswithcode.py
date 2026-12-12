"""Tests for the Papers with Code tools in ``tools/paperswithcode.py``.

The provider is patched at the module object, so these cover the tool layer only:
slices, envelopes, suggestions and bounds.
"""

import inspect
import re
from typing import Any

import pytest

from academic_tools_mcp.providers import openalex, paperswithcode
from academic_tools_mcp.tools import paperswithcode as pwc_tools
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
    @pytest.mark.parametrize(
        ("repo_count", "max_repos", "expected_urls", "expected_count", "expected_truncated"),
        [
            pytest.param(4, 3, ["u-official", "u-many", "u-few"], 4, True, id="ranked_and_capped"),
            pytest.param(
                595, 50, ["u-official", "u-many", "u-few", "u-none"], 595, True, id="upstream_more"
            ),
            pytest.param(
                None, 50, ["u-official", "u-many", "u-few", "u-none"], 4, False, id="missing_total"
            ),
        ],
    )
    async def test_repository_ranking_and_truncation(
        self, monkeypatch, repo_count, max_repos, expected_urls, expected_count, expected_truncated
    ):
        _patch_paper(monkeypatch, {**_RECORD, "repository_count": repo_count})

        result = await pwc_tools.get_paper_code("arXiv:1706.03762v7", max_repositories=max_repos)

        assert [r["url"] for r in result["repositories"]] == expected_urls
        assert result["repository_count"] == expected_count
        assert result["repositories_truncated"] is expected_truncated
        assert result["arxiv_id"] == "1706.03762"
        assert result["pwc_url"] == "https://paperswithcode.co/paper/1706.03762"

    @pytest.mark.asyncio
    async def test_a_doi_gets_the_arxiv_suggestion(self, monkeypatch):
        result = await pwc_tools.get_paper_code("10.1234/example")

        assert result["not_found"] is True
        assert "get_paper_metadata" in result["suggestion"]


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
    """`_suggest`'s four branches produce tailored advice per error classification."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error_payload", "expected_in", "expected_not_in"),
        [
            ({"error": "none", "not_found": True}, "search_paperswithcode", None),
            (
                {"error": "429", "retryable": True, "retry_after_seconds": 30},
                "retry_after_seconds",
                None,
            ),
            ({"error": "503", "retryable": True}, "retry shortly", "retry_after_seconds"),
            ({"error": "400 Bad Request"}, "rejected the request", None),
        ],
        ids=["not_found", "rate_limit", "transient_no_retry_after", "unclassified_refusal"],
    )
    async def test_error_suggestions(
        self, monkeypatch, error_payload, expected_in, expected_not_in
    ):
        _patch_paper(monkeypatch, error_payload)

        result = await pwc_tools.get_paper_code("1706.03762")

        assert expected_in in result["suggestion"]
        if expected_not_in is not None:
            assert expected_not_in not in result["suggestion"]

    @pytest.mark.asyncio
    async def test_the_suggestion_survives_the_return_from_paper(self, monkeypatch):
        _patch_paper(monkeypatch, {"error": "none", "not_found": True})

        for tool in (pwc_tools.get_paper_code, pwc_tools.get_paper_catalog):
            assert "suggestion" in await tool("1706.03762")


class TestCatalogForceRefreshThreading:
    """`force_refresh` reaches every underlying provider call."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("flag", [True, False])
    @pytest.mark.parametrize(
        ("tool", "arg", "expected_providers"),
        [
            (pwc_tools.get_paper_code, "1706.03762", ("paper",)),
            (pwc_tools.get_paper_catalog, "1706.03762", ("paper",)),
            (pwc_tools.get_paper_evaluations, "1706.03762", ("paper", "evals")),
            (pwc_tools.get_benchmark_leaderboard, "wmt14", ("leaderboard",)),
        ],
        ids=["code", "catalog", "evaluations", "leaderboard"],
    )
    async def test_force_refresh_threading(self, monkeypatch, flag, tool, arg, expected_providers):
        recorded = {
            "paper": _patch_paper(monkeypatch, _RECORD),
            "evals": stub_async(
                monkeypatch,
                paperswithcode,
                "get_paper_evaluations",
                {"total_results": 1, "next_page": None, "evaluations": []},
            ),
            "leaderboard": stub_async(
                monkeypatch,
                paperswithcode,
                "get_leaderboard",
                {
                    "benchmark": {"name": "WMT14"},
                    "total_results": 1,
                    "next_page": None,
                    "evaluations": [],
                },
            ),
        }

        await tool(arg, force_refresh=flag)

        for key in expected_providers:
            assert [kw["force_refresh"] for _, kw in recorded[key]] == [flag]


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
    @pytest.mark.parametrize(
        ("oa_attr", "oa_payload", "identifier", "expected_flag", "expected_in_suggestion"),
        [
            (
                "get_work",
                {"id": "https://openalex.org/W1", "doi": "https://doi.org/10.1038/nature12373"},
                "10.1038/nature12373",
                "not_found",
                "get_paper_metadata",
            ),
            (
                "get_work",
                {"error": "503", "retryable": True},
                "10.5555/3295222.3295349",
                "retryable",
                "get_paper_metadata",
            ),
            (
                "resolve_pmid",
                {"error": "503", "retryable": True},
                "pmid:20079334",
                "retryable",
                "pubmed.ncbi.nlm.nih.gov",
            ),
        ],
        ids=["doi_without_arxiv_id", "transient_openalex_error", "pmid_trade_error"],
    )
    async def test_non_arxiv_error_cases(
        self, monkeypatch, oa_attr, oa_payload, identifier, expected_flag, expected_in_suggestion
    ):
        stub_async(monkeypatch, openalex, oa_attr, oa_payload)

        result = await pwc_tools.get_paper_code(identifier)

        assert result[expected_flag] is True
        assert expected_in_suggestion in result["suggestion"]


_TOOLS = (
    pwc_tools.get_paper_code,
    pwc_tools.get_paper_catalog,
    pwc_tools.get_paper_evaluations,
    pwc_tools.get_pwc_task,
    pwc_tools.get_benchmark_leaderboard,
    pwc_tools.search_paperswithcode,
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
    assert checked or tool in (pwc_tools.get_pwc_task, pwc_tools.get_paper_catalog)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_paper_code", "get_paper_catalog"])
async def test_every_returned_key_is_named_in_the_docstring(monkeypatch, name):
    _patch_paper(monkeypatch, _RECORD)
    tool = getattr(pwc_tools, name)

    result = await tool("1706.03762")

    doc = inspect.getdoc(tool) or ""
    for key in result:
        assert re.search(rf"\b{re.escape(key)}\b", doc), f"{name} returns undocumented {key}"
