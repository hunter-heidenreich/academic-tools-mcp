"""Cross-tool MCP contract suite.

Pins the four uniform tool-layer invariants across MCP tool families in one
table-driven suite instead of duplicating them per module:

1. ``force_refresh`` passthrough to every underlying provider call
2. Provider error suggestion enrichment & verdict preservation
   (``retryable``, ``not_found``, non-empty accurate ``suggestion``)
3. DOI-only early rejection (non-DOI identifiers refused locally with 0 provider calls)
4. MCP schema ``Field`` upper bounds matching provider ``MAX_*`` constants
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest

from academic_tools_mcp.providers import (
    acl,
    arxiv,
    biorxiv,
    crossref,
    neurips,
    openalex,
    opencitations,
    openreview,
    paperswithcode as pwc,
    pmlr,
    wikipedia,
)
from academic_tools_mcp.tools import (
    graph,
    paper,
    paperswithcode as pwc_tools,
    search,
    wikipedia as wiki_tools,
)
from tests.helpers.provider_fakes import stub_async, stub_async_fail

_PWC_LISTS = (
    "repositories",
    "project_pages",
    "hf_models",
    "hf_datasets",
    "hf_spaces",
    "tasks",
    "methods",
    "introduced_benchmarks",
    "introduced_frameworks",
    "leaderboard_ranks",
    "organizations",
    "predecessors",
    "successors",
)
_PWC_RECORD: dict[str, Any] = {
    "pwc_id": "755",
    "arxiv_id": "1706.03762",
    "title": "Attention Is All You Need",
    "published": "2017-06-12",
    "tldr": "Transformers.",
    "authors": [{"name": "Ashish Vaswani", "hf_username": "essentialite"}],
    "conference": None,
    "conference_url": None,
    "conference_award": None,
    "has_official_implementation": True,
    "repository_count": 0,
    "hf_artifact_counts": {"models": None, "datasets": None, "spaces": None},
    **{k: [] for k in _PWC_LISTS},
}
_PWC_EVALS = {"total_results": 1, "next_page": None, "evaluations": []}
_PWC_LB = {"benchmark": {"name": "WMT14"}, "total_results": 1, "next_page": None, "evaluations": []}
_PAPER_STUB = {"id": "http://arxiv.org/abs/2301.00001v1", "doi": "10.1101/x"}
_GRAPH_STUBS: tuple[tuple[Any, str, Any], ...] = (
    (crossref, "get_work", {"reference": []}),
    (opencitations, "get_references", {"references": [], "count": 0}),
    (opencitations, "get_citations", {"citations": [], "count": 0}),
    (openalex, "get_work", {"id": "W1", "cited_by_count": 0}),
)


# ---------------------------------------------------------------------------
# 1. force_refresh passthrough
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ForceRefreshSpec:
    """Declarative spec for one tool's ``force_refresh`` passthrough."""

    tool: Callable[..., Awaitable[Any]]
    arg: str
    stubs: tuple[tuple[Any, str, Any], ...]
    tag: str = ""
    kwargs: dict[str, Any] = field(default_factory=dict)
    expected_called: tuple[int, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.tool.__name__}[{self.tag}]" if self.tag else self.tool.__name__


def _fr(
    tool: Callable[..., Awaitable[Any]],
    arg: str,
    prov: Any,
    attr: str,
    payload: Any,
    tag: str = "",
) -> ForceRefreshSpec:
    return ForceRefreshSpec(tool, arg, ((prov, attr, payload),), tag=tag)


def _fr_graph(
    tool: Callable[..., Awaitable[Any]],
    called: tuple[int, ...],
    tag: str = "",
    **kwargs: Any,
) -> ForceRefreshSpec:
    return ForceRefreshSpec(
        tool, "10.1234/x", _GRAPH_STUBS, tag=tag, kwargs=kwargs, expected_called=called
    )


FORCE_REFRESH_SPECS: tuple[ForceRefreshSpec, ...] = (
    *(
        _fr(tool, ident, prov, attr, _PAPER_STUB, tag=label)
        for label, ident, prov, attr in (
            ("arxiv", "2301.00001", arxiv, "get_paper"),
            ("biorxiv", "10.1101/x", biorxiv, "get_paper"),
            ("openalex", "10.1234/x", openalex, "get_work"),
        )
        for tool in (
            paper.get_paper_metadata,
            paper.get_paper_authors,
            paper.get_paper_abstract,
            paper.get_paper_bibtex,
        )
    ),
    _fr(paper.get_author, "A123", openalex, "get_author", {"display_name": "Ada", "id": "A123"}),
    _fr(paper.get_institution, "I1", openalex, "get_institution", {"id": "I1"}),
    _fr(paper.get_paper_versions, "2301.00001", arxiv, "get_versions", {"versions": []}, "arxiv"),
    _fr(
        paper.get_paper_versions,
        "10.1101/2024.01.01.573838",
        biorxiv,
        "get_paper",
        {"doi": "10.1101/2024.01.01.573838", "versions": []},
        "biorxiv",
    ),
    _fr(paper.get_paper_updates, "10.1234/x", crossref, "get_work", {"DOI": "10.1234/x"}),
    _fr(pwc_tools.get_paper_code, "1706.03762", pwc, "get_paper", _PWC_RECORD),
    _fr(pwc_tools.get_paper_catalog, "1706.03762", pwc, "get_paper", _PWC_RECORD),
    ForceRefreshSpec(
        pwc_tools.get_paper_evaluations,
        "1706.03762",
        ((pwc, "get_paper", _PWC_RECORD), (pwc, "get_paper_evaluations", _PWC_EVALS)),
    ),
    _fr(pwc_tools.get_pwc_task, "machine-translation", pwc, "get_task", {"id": "6", "name": "MT"}),
    _fr(pwc_tools.get_benchmark_leaderboard, "wmt14", pwc, "get_leaderboard", _PWC_LB),
    _fr_graph(graph.get_paper_references_count, (0, 1)),
    _fr_graph(graph.get_paper_references, (0, 1), "auto", source="auto"),
    _fr_graph(graph.get_paper_references, (0,), "crossref", source="crossref"),
    _fr_graph(graph.get_paper_references, (1,), "opencitations", source="opencitations"),
    _fr_graph(graph.get_paper_citations_count, (2, 3)),
    _fr_graph(graph.get_paper_citations, (2,)),
    _fr(
        wiki_tools.get_wikipedia_summary, "Photosynthesis", wikipedia, "get_summary", {"title": "P"}
    ),
)


class TestToolForceRefreshContract:
    @pytest.mark.parametrize("spec", FORCE_REFRESH_SPECS, ids=[s.id for s in FORCE_REFRESH_SPECS])
    @pytest.mark.asyncio
    async def test_force_refresh_reaches_every_expected_provider(
        self, monkeypatch: pytest.MonkeyPatch, spec: ForceRefreshSpec
    ):
        recorded = [stub_async(monkeypatch, p, a, pl) for p, a, pl in spec.stubs]

        await spec.tool(spec.arg, force_refresh=False, **spec.kwargs)
        await spec.tool(spec.arg, force_refresh=True, **spec.kwargs)

        expected = set(spec.expected_called or range(len(spec.stubs)))
        for idx, calls in enumerate(recorded):
            if idx in expected:
                assert [kw.get("force_refresh") for _, kw in calls] == [False, True]
            else:
                assert calls == []


# ---------------------------------------------------------------------------
# 2. Error suggestion enrichment & verdict preservation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ErrorSpec:
    """Declarative spec for tool-level error verdict preservation and suggestions."""

    tool: Callable[..., Awaitable[dict[str, Any]]]
    arg: str
    provider: Any
    attr: str
    payload: dict[str, Any]
    tag: str = ""
    kwargs: dict[str, Any] = field(default_factory=dict)
    flag: tuple[str, bool] | None = None
    equals: str | None = None
    contains: str | None = None
    excludes: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{self.tool.__name__}[{self.tag}]" if self.tag else self.tool.__name__


E = ErrorSpec
_NF = {"error": "not found", "not_found": True}
_RT = {"error": "transient error", "retryable": True}
_S_ABS = ("results", "result_count")

ERROR_ENRICHMENT_SPECS: tuple[ErrorSpec, ...] = (
    # Entity / auxiliary paper tools
    E(
        paper.get_author,
        "nope",
        openalex,
        "get_author",
        _NF,
        flag=("not_found", True),
        contains="get_paper_authors",
    ),
    E(paper.get_institution, "I9", openalex, "get_institution", _NF, flag=("not_found", True)),
    E(
        paper.get_paper_versions,
        "2301.99999",
        arxiv,
        "get_versions",
        _NF,
        tag="arxiv",
        flag=("not_found", True),
        equals=paper._METADATA_HINT_BY_SOURCE["arxiv"],
    ),
    E(
        paper.get_paper_versions,
        "10.1101/2024.01.01.573838",
        biorxiv,
        "get_paper",
        _RT,
        tag="biorxiv",
        flag=("retryable", True),
        equals=paper._METADATA_HINT_BY_SOURCE["biorxiv"],
    ),
    E(
        paper.get_paper_updates,
        "10.1234/missing",
        crossref,
        "get_work",
        _NF,
        flag=("not_found", True),
    ),
    # Search tools
    E(
        search.search_arxiv,
        "ti:",
        arxiv,
        "search_papers",
        {"error": "rejected", "retryable": False},
        tag="rejected",
        flag=("retryable", False),
        contains="Rewrite the query",
        excludes=("temporarily unavailable",),
        absent=_S_ABS,
    ),
    E(
        search.search_arxiv,
        "q",
        arxiv,
        "search_papers",
        _RT,
        tag="transient",
        flag=("retryable", True),
        contains="temporarily unavailable",
        absent=_S_ABS,
    ),
    E(
        search.search_crossref_by_title,
        "q",
        crossref,
        "search_works",
        _RT,
        flag=("retryable", True),
        contains="search_arxiv",
        absent=_S_ABS,
    ),
    E(
        search.search_openalex,
        "q",
        openalex,
        "search_works",
        _RT,
        flag=("retryable", True),
        absent=_S_ABS,
    ),
    E(
        search.search_authors,
        "q",
        openalex,
        "search_authors",
        _RT,
        flag=("retryable", True),
        absent=_S_ABS,
    ),
    E(
        search.autocomplete_openalex,
        "q",
        openalex,
        "autocomplete",
        _RT,
        flag=("retryable", True),
        absent=_S_ABS,
    ),
    # Papers with Code tools
    E(
        pwc_tools.get_paper_code,
        "1706.03762",
        pwc,
        "get_paper",
        _NF,
        tag="not_found",
        flag=("not_found", True),
        contains="search_paperswithcode",
    ),
    E(
        pwc_tools.get_paper_code,
        "1706.03762",
        pwc,
        "get_paper",
        {"error": "429", "retryable": True, "retry_after_seconds": 30},
        tag="rate_limit",
        flag=("retryable", True),
        contains="retry_after_seconds",
    ),
    E(
        pwc_tools.get_paper_code,
        "1706.03762",
        pwc,
        "get_paper",
        _RT,
        tag="transient",
        flag=("retryable", True),
        contains="retry shortly",
        excludes=("retry_after_seconds",),
    ),
    E(
        pwc_tools.get_paper_code,
        "1706.03762",
        pwc,
        "get_paper",
        {"error": "400 Bad Request"},
        tag="refusal",
        contains="rejected the request",
    ),
    E(pwc_tools.get_paper_catalog, "1706.03762", pwc, "get_paper", _NF, flag=("not_found", True)),
    E(
        pwc_tools.get_pwc_task,
        "nope",
        pwc,
        "get_task",
        _NF,
        flag=("not_found", True),
        contains="get_paper_catalog",
    ),
    # Graph single-source error paths
    E(
        graph.get_paper_references,
        "10.1234/x",
        opencitations,
        "get_references",
        _NF,
        tag="opencitations",
        kwargs={"source": "opencitations"},
        flag=("not_found", True),
        absent=("references",),
    ),
    E(
        graph.get_paper_references,
        "10.1234/x",
        crossref,
        "get_work",
        _NF,
        tag="crossref",
        kwargs={"source": "crossref"},
        flag=("not_found", True),
        contains="search_crossref_by_title",
        absent=("references",),
    ),
    E(
        graph.get_paper_citations,
        "10.1234/x",
        opencitations,
        "get_citations",
        _RT,
        flag=("retryable", True),
        contains="source='openalex'",
        absent=("citations",),
    ),
    # Wikipedia tools
    E(
        wiki_tools.search_wikipedia,
        "x",
        wikipedia,
        "search",
        {"error": "badvalue", "retryable": False},
        tag="refused",
        flag=("retryable", False),
        contains="Rewrite",
        excludes=("retry", "Retry"),
        absent=("result_count",),
    ),
    E(
        wiki_tools.search_wikipedia,
        "x",
        wikipedia,
        "search",
        {"error": "HTTP 429"},
        tag="rate_limit",
        contains="retry",
        absent=("result_count",),
    ),
    E(
        wiki_tools.get_wikipedia_summary,
        "Xyzzy",
        wikipedia,
        "get_summary",
        _NF,
        flag=("not_found", True),
        contains="search_wikipedia",
    ),
)


class TestToolErrorEnrichmentContract:
    @pytest.mark.parametrize(
        "spec", ERROR_ENRICHMENT_SPECS, ids=[s.id for s in ERROR_ENRICHMENT_SPECS]
    )
    @pytest.mark.asyncio
    async def test_provider_error_keeps_verdict_and_gains_suggestion(
        self, monkeypatch: pytest.MonkeyPatch, spec: ErrorSpec
    ):
        stub_async(monkeypatch, spec.provider, spec.attr, spec.payload)

        result = await spec.tool(spec.arg, **spec.kwargs)

        assert "error" in result
        assert isinstance(result.get("suggestion"), str) and result["suggestion"].strip()
        if spec.flag is not None:
            assert result[spec.flag[0]] is spec.flag[1]
        if spec.equals is not None:
            assert result["suggestion"] == spec.equals
        if spec.contains is not None:
            assert spec.contains in result["suggestion"]
        for forbidden in spec.excludes:
            assert forbidden not in result["suggestion"]
        for key in spec.absent:
            assert key not in result


# ---------------------------------------------------------------------------
# 3. DOI-only early rejection
# ---------------------------------------------------------------------------

_DOI_ONLY_TOOLS = (
    graph.get_paper_references_count,
    graph.get_paper_references,
    graph.get_paper_citations_count,
    graph.get_paper_citations,
    paper.get_paper_updates,
)
_NON_DOI_IDENTIFIERS = ("2301.00001", "hep-th/9901001", "my-paper-2024", "", "10.123/x")


class TestDoiOnlyEarlyRejectionContract:
    """DOI-only tools refuse non-DOIs locally with 0 provider calls."""

    @pytest.fixture(autouse=True)
    def _no_provider_calls(self, monkeypatch: pytest.MonkeyPatch):
        msg = "a non-DOI must be rejected before any provider call"
        for provider, attr in (
            (crossref, "get_work"),
            (opencitations, "get_references"),
            (opencitations, "get_citations"),
            (openalex, "get_work"),
            (openalex, "resolve_pmid"),
            (openalex, "resolve_work_id"),
            (acl, "get_paper"),
        ):
            stub_async_fail(monkeypatch, provider, attr, msg)

    @pytest.mark.parametrize("tool", _DOI_ONLY_TOOLS, ids=lambda t: t.__name__)
    @pytest.mark.parametrize("identifier", _NON_DOI_IDENTIFIERS)
    @pytest.mark.asyncio
    async def test_non_doi_refused_locally_without_network(
        self, tool: Callable[[str], Awaitable[dict[str, Any]]], identifier: str
    ):
        result = await tool(identifier)

        assert "error" in result
        assert result["not_found"] is True
        assert "retryable" not in result
        assert isinstance(result.get("suggestion"), str) and result["suggestion"].strip()


# ---------------------------------------------------------------------------
# 4. MCP schema bound constants
# ---------------------------------------------------------------------------


def _extract_le_bounds(tool: Callable[..., Any]) -> dict[str, int]:
    bounds: dict[str, int] = {}
    for name, param in inspect.signature(tool).parameters.items():
        for meta in getattr(param.annotation, "__metadata__", ()):
            le = next(
                (m.le for m in getattr(meta, "metadata", ()) if getattr(m, "le", None) is not None),
                None,
            )
            if le is not None:
                bounds[name] = le
    return bounds


_PWC_PAGE_BOUNDS = {"page": pwc.MAX_PAGE, "page_size": pwc.MAX_PAGE_SIZE}
_SCHEMA_BOUND_CASES: tuple[tuple[Callable[..., Any], dict[str, int]], ...] = (
    (search.search_arxiv, {"max_results": arxiv.MAX_SEARCH_RESULTS}),
    (search.search_openreview, {"max_results": openreview.MAX_SEARCH_LIMIT}),
    (search.search_pmlr, {"max_results": pmlr.MAX_SEARCH_RESULTS, "year": search.SEARCH_YEAR_MAX}),
    (
        search.search_neurips,
        {"max_results": neurips.MAX_SEARCH_RESULTS, "year": search.SEARCH_YEAR_MAX},
    ),
    (
        search.search_crossref_by_title,
        {"max_results": crossref.MAX_SEARCH_ROWS, "year": search.SEARCH_YEAR_MAX},
    ),
    (
        search.search_openalex,
        {
            "max_results": openalex.MAX_SEARCH_RESULTS,
            "year": search.SEARCH_YEAR_MAX,
            "from_year": search.SEARCH_YEAR_MAX,
            "to_year": search.SEARCH_YEAR_MAX,
        },
    ),
    (search.search_authors, {"max_results": openalex.MAX_SEARCH_RESULTS}),
    (wiki_tools.search_wikipedia, {"limit": wikipedia.MAX_SEARCH_LIMIT}),
    (pwc_tools.get_paper_code, {"max_repositories": pwc.MAX_REPOSITORIES}),
    (pwc_tools.get_paper_catalog, {}),
    (pwc_tools.get_paper_evaluations, _PWC_PAGE_BOUNDS),
    (pwc_tools.get_pwc_task, {}),
    (pwc_tools.get_benchmark_leaderboard, _PWC_PAGE_BOUNDS),
    (pwc_tools.search_paperswithcode, _PWC_PAGE_BOUNDS),
)


class TestMcpSchemaBoundsContract:
    @pytest.mark.parametrize(
        ("tool", "expected_bounds"),
        _SCHEMA_BOUND_CASES,
        ids=[t.__name__ for t, _ in _SCHEMA_BOUND_CASES],
    )
    def test_field_upper_bounds_match_provider_constants(
        self, tool: Callable[..., Any], expected_bounds: dict[str, int]
    ):
        assert _extract_le_bounds(tool) == expected_bounds
