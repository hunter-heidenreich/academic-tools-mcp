"""Tests for the reference/citation graph tools in ``tools/graph.py``.

Covers the auto-source survey and its hysteresis, pagination, the
Crossref row formatters, and the partial-failure envelope.
"""

import pytest

from academic_tools_mcp.providers import acl, crossref, openalex, opencitations
from academic_tools_mcp.tools import graph
from tests.helpers.provider_fakes import stub_async, stub_async_fail


def _stub_openalex_work(monkeypatch, work=None):
    """The citations survey reads OpenAlex too; most tests only care about the other source."""

    stub_async(
        monkeypatch,
        openalex,
        "get_work",
        {"id": "W1", "cited_by_count": 0} if work is None else work,
    )


# ---------------------------------------------------------------------------
# get_paper_references: source="auto" picks the bigger provider
# ---------------------------------------------------------------------------


class TestReferencesAutoSource:
    """source='auto' fires Crossref and OpenCitations in parallel and pages
    from the better-covered source — saves a turn vs. calling
    get_paper_references_count first. Selection is biased toward Crossref by
    `_CROSSREF_HYSTERESIS`: OpenCitations wins only on a material margin, not
    on a row or two. The exact edge is pinned in TestHysteresisBoundary.
    """

    @pytest.mark.asyncio
    async def test_auto_falls_back_when_one_source_errors(self, monkeypatch):
        # Crossref errors (e.g. no record), OpenCitations succeeds —
        # auto must serve from OpenCitations, not propagate the Crossref
        # error.

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {"error": "No work found on Crossref for DOI: 10.1234/x"},
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"references": [{"doi": "10.2/a"}], "count": 1},
        )

        result = await graph.get_paper_references("10.1234/x", source="auto")
        assert result["_source"] == "opencitations"
        assert result["total"] == 1

    @pytest.mark.asyncio
    async def test_auto_returns_combined_error_when_both_sources_fail(self, monkeypatch):

        stub_async(monkeypatch, crossref, "get_work", {"error": "Crossref says no"})
        stub_async(monkeypatch, opencitations, "get_references", {"error": "OpenCitations says no"})

        result = await graph.get_paper_references("10.1234/x", source="auto")
        assert "error" in result
        assert result["sources"]["crossref"]["error"] == "Crossref says no"
        assert result["sources"]["opencitations"]["error"] == "OpenCitations says no"

    @pytest.mark.asyncio
    async def test_explicit_source_skips_survey(self, monkeypatch):
        # When the agent commits to a source, only that one runs.
        # Important — paginating page=2..N must not re-survey.
        cr_calls = stub_async(monkeypatch, crossref, "get_work", {"reference": []})
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"references": [{"doi": f"10.2/{i}"} for i in range(50)], "count": 50},
        )

        result = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=2, page_size=10
        )
        assert result["_source"] == "opencitations"
        assert result["page"] == 2
        assert cr_calls == [], "explicit source must not trigger the survey of the other source"

    @pytest.mark.asyncio
    async def test_an_explicit_source_surfaces_its_error_with_a_suggestion(self, monkeypatch):
        # No survivor to fall back on when the agent pinned the source, so the
        # provider's structured error has to reach the agent intact — and
        # `not_found` must survive, since that is what says "stop retrying".

        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"error": "No references found on OpenCitations", "not_found": True},
        )

        result = await graph.get_paper_references("10.1234/x", source="opencitations")

        assert result["not_found"] is True
        assert "suggestion" in result
        assert "references" not in result

    @pytest.mark.asyncio
    async def test_auto_empty_winner_surfaces_other_source_failure(self, monkeypatch):
        # Crossref errors transiently; OpenCitations succeeds but with zero
        # references. The empty OpenCitations page must NOT read as a
        # confident "no references" — it carries partial_failure so the
        # agent knows Crossref failed and is worth a retry.

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {"error": "Transient: Crossref 503", "retryable": True},
        )
        stub_async(monkeypatch, opencitations, "get_references", {"references": [], "count": 0})

        result = await graph.get_paper_references("10.1234/x", source="auto")
        assert result["_source"] == "opencitations"
        assert result["total"] == 0
        assert result["partial_failure"]["source"] == "crossref"
        assert result["partial_failure"]["error"] == "Transient: Crossref 503"
        assert result["partial_failure"]["retryable"] is True

    @pytest.mark.asyncio
    async def test_auto_both_fail_preserves_retryable(self, monkeypatch):
        # The combined-error response must forward the structured retryable
        # flag, not just the message string, so the agent can tell a
        # transient failure from a definitive one.

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {"error": "Transient: Crossref 503", "retryable": True},
        )
        stub_async(monkeypatch, opencitations, "get_references", {"error": "OpenCitations says no"})

        result = await graph.get_paper_references("10.1234/x", source="auto")
        assert "error" in result
        assert result["sources"]["crossref"]["error"] == "Transient: Crossref 503"
        assert result["sources"]["crossref"]["retryable"] is True
        assert result["sources"]["opencitations"]["error"] == "OpenCitations says no"

    @pytest.mark.asyncio
    async def test_auto_page_gt_one_requires_pinned_source(self, monkeypatch):
        """Paginating past page 1 with source='auto' is rejected before any provider call."""
        stub_async_fail(monkeypatch, crossref, "get_work", "page>1 auto must not survey Crossref")
        stub_async_fail(
            monkeypatch,
            opencitations,
            "get_references",
            "page>1 auto must not survey OpenCitations",
        )

        result = await graph.get_paper_references("10.1234/x", source="auto", page=2)
        assert "error" in result
        assert "_source" in result["suggestion"]


class TestGraphToolsRejectNonDois:
    """The graph tools are DOI-only and must say so without a round-trip.

    Crossref and OpenCitations have no other identifier space. Forwarding an
    arXiv ID buys a 404 and then negative-caches a key that could never have
    resolved, so the shape check happens locally, using the same predicate as
    the metadata dispatcher.
    """

    @pytest.fixture(autouse=True)
    def _no_provider_calls(self, monkeypatch):

        stub_async_fail(
            monkeypatch, crossref, "get_work", "a non-DOI must be rejected before any provider call"
        )
        stub_async_fail(
            monkeypatch,
            opencitations,
            "get_references",
            "a non-DOI must be rejected before any provider call",
        )
        stub_async_fail(
            monkeypatch,
            opencitations,
            "get_citations",
            "a non-DOI must be rejected before any provider call",
        )
        stub_async_fail(
            monkeypatch, openalex, "get_work", "a non-DOI must be rejected before any provider call"
        )

    @pytest.mark.parametrize(
        "identifier", ["2301.00001", "hep-th/9901001", "my-paper-2024", "", "10.123/x"]
    )
    @pytest.mark.asyncio
    async def test_every_graph_tool_rejects(self, identifier):
        for call in (
            graph.get_paper_references_count(identifier),
            graph.get_paper_references(identifier),
            graph.get_paper_citations_count(identifier),
            graph.get_paper_citations(identifier),
        ):
            result = await call
            assert "error" in result
            assert result["not_found"] is True
            assert "suggestion" in result

    @pytest.mark.asyncio
    async def test_a_doi_url_is_accepted_not_rejected(self, monkeypatch):
        # The guard normalizes first, so every accepted DOI spelling passes it.

        stub_async(monkeypatch, opencitations, "get_citations", {"count": 7})
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("https://doi.org/10.1234/x")
        assert result["count"] == 7


class TestGraphToolsAcceptPmids:
    """The graph tools *hand out* a ``pmid`` on every OpenCitations row, so they
    must take one back. Before this, a citing row carrying a ``pmid`` and no
    ``doi`` was a dead end: the docstring told the agent to chain the identifier
    into another tool, and no tool accepted it.
    """

    @pytest.fixture(autouse=True)
    def _resolve(self, monkeypatch):

        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"},
        )

    @pytest.mark.parametrize(
        "spelling", ["pmid:20079334", "20079334", "https://pubmed.ncbi.nlm.nih.gov/20079334/"]
    )
    @pytest.mark.asyncio
    async def test_citations_count_resolves_and_echoes_the_doi(self, monkeypatch, spelling):
        calls = stub_async(monkeypatch, opencitations, "get_citations", {"count": 7})
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count(spelling)

        assert result["count"] == 7
        assert result["doi"] == "10.1234/x"
        assert [args[0] for args, _ in calls] == ["10.1234/x"]

    @pytest.mark.asyncio
    async def test_an_unresolvable_pmid_errors_rather_than_reaching_a_provider(self, monkeypatch):

        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"error": "No work found for PMID: 99999999", "not_found": True},
        )
        stub_async_fail(
            monkeypatch,
            opencitations,
            "get_citations",
            "a PMID that did not resolve must not reach a provider",
        )

        result = await graph.get_paper_citations_count("pmid:99999999")

        assert result["not_found"] is True
        assert "suggestion" in result


class TestReferencesCount:
    """`get_paper_references_count` surveys both providers in parallel so an
    agent can compare coverage before committing to one for pagination.

    Its partial-failure branch is the only shape in the graph family that no
    other test exercises end-to-end: `get_paper_references` reports a failed
    source through `partial_failure` on the winning page, while this tool
    reports it in place, inside `sources`.
    """

    @pytest.mark.asyncio
    async def test_reports_both_counts(self, monkeypatch):

        stub_async(
            monkeypatch, crossref, "get_work", {"reference": [{"DOI": "10.1/a"}, {"DOI": "10.1/b"}]}
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"references": [{"doi": "10.2/a"}], "count": 1},
        )

        result = await graph.get_paper_references_count("10.1234/x")

        assert result["doi"] == "10.1234/x"
        assert result["sources"]["crossref"] == {"count": 2}
        assert result["sources"]["opencitations"] == {"count": 1}

    @pytest.mark.asyncio
    async def test_a_work_with_no_reference_list_counts_zero(self, monkeypatch):
        # Crossref omits `reference` entirely when the publisher deposited
        # none — that is a count of 0, not an error.

        stub_async(monkeypatch, crossref, "get_work", {"DOI": "10.1234/x"})
        stub_async(monkeypatch, opencitations, "get_references", {"references": [], "count": 0})

        result = await graph.get_paper_references_count("10.1234/x")

        assert result["sources"]["crossref"] == {"count": 0}
        assert result["sources"]["opencitations"] == {"count": 0}

    @pytest.mark.asyncio
    async def test_one_source_failing_does_not_hide_the_other(self, monkeypatch):

        stub_async(
            monkeypatch, crossref, "get_work", {"error": "Crossref timed out", "retryable": True}
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"references": [{"doi": "10.2/a"}], "count": 1},
        )

        result = await graph.get_paper_references_count("10.1234/x")

        assert result["sources"]["opencitations"] == {"count": 1}
        assert result["sources"]["crossref"]["retryable"] is True
        assert "count" not in result["sources"]["crossref"]

    @pytest.mark.asyncio
    async def test_structured_error_fields_are_forwarded_not_flattened(self, monkeypatch):
        # The survey exists so an agent can choose a source. A bare message
        # can't distinguish "transiently unavailable" from "definitively
        # absent", so the whole structured signal rides along.

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {
                "error": "Local backpressure",
                "retryable": True,
                "backpressure": True,
                "max_concurrency": 3,
                "retry_after_seconds": 0.1,
            },
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"error": "No references found", "not_found": True},
        )

        result = await graph.get_paper_references_count("10.1234/x")

        cr = result["sources"]["crossref"]
        assert cr["backpressure"] is True
        assert cr["max_concurrency"] == 3
        assert cr["retry_after_seconds"] == 0.1
        assert result["sources"]["opencitations"]["not_found"] is True

    @pytest.mark.asyncio
    async def test_both_failing_still_reports_per_source(self, monkeypatch):
        # Unlike get_paper_references, this tool has no page to return, so a
        # double failure is not a top-level error — it is two error entries.

        stub_async(monkeypatch, crossref, "get_work", {"error": "Crossref down"})
        stub_async(monkeypatch, opencitations, "get_references", {"error": "OpenCitations down"})

        result = await graph.get_paper_references_count("10.1234/x")

        assert "error" not in result
        assert result["sources"]["crossref"]["error"] == "Crossref down"
        assert result["sources"]["opencitations"]["error"] == "OpenCitations down"


class TestGraphPagination:
    """`_page` is the one home for the slice arithmetic every graph response
    carries, and `has_more` is the field an agent's walk terminates on."""

    @staticmethod
    def _refs(n):
        return {"references": [{"doi": f"10.2/{i}"} for i in range(n)], "count": n}

    @pytest.mark.asyncio
    async def test_consecutive_pages_are_disjoint_and_cover_the_list(self, monkeypatch):

        stub_async(monkeypatch, opencitations, "get_references", TestGraphPagination._refs(25))

        first = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=1, page_size=10
        )
        second = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=2, page_size=10
        )
        third = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=3, page_size=10
        )

        assert first["has_more"] is True
        assert second["has_more"] is True
        assert third["has_more"] is False
        assert len(third["references"]) == 5

        walked = first["references"] + second["references"] + third["references"]
        assert walked == [{"doi": f"10.2/{i}"} for i in range(25)]
        assert all(r["total"] == 25 for r in (first, second, third))

    @pytest.mark.asyncio
    async def test_a_page_past_the_end_is_empty_and_says_so(self, monkeypatch):

        stub_async(monkeypatch, opencitations, "get_references", TestGraphPagination._refs(3))

        result = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=9, page_size=20
        )

        assert result["references"] == []
        assert result["has_more"] is False
        assert result["total"] == 3, "total still names the full list, so the overshoot is visible"

    @pytest.mark.parametrize("page_size", [1, 50])
    @pytest.mark.asyncio
    async def test_both_page_size_bounds_are_honoured(self, monkeypatch, page_size):
        # Exactly at a cap must pass; the MCP boundary refuses anything past it.

        stub_async(monkeypatch, opencitations, "get_references", TestGraphPagination._refs(60))

        result = await graph.get_paper_references(
            "10.1234/x", source="opencitations", page=1, page_size=page_size
        )

        assert len(result["references"]) == page_size
        assert result["has_more"] is True

    @pytest.mark.asyncio
    async def test_citations_paginate_on_the_same_arithmetic(self, monkeypatch):

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"citations": [{"doi": f"10.3/{i}"} for i in range(7)], "count": 7},
        )

        result = await graph.get_paper_citations("10.1234/x", page=2, page_size=5)

        assert result["citations"] == [{"doi": "10.3/5"}, {"doi": "10.3/6"}]
        assert result["has_more"] is False
        assert result["total"] == 7


class TestCrossrefReferenceFormatting:
    """The per-entry shape `get_paper_references` promises for `source="crossref"`."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param(
                {
                    "key": "ref12",
                    "DOI": "10.1/a",
                    "author": "Curie",
                    "article-title": "On Radioactivity",
                    "year": "1898",
                    "journal-title": "Comptes Rendus",
                    "volume": "127",
                    "first-page": "1215",
                    "unstructured": "Curie, M. (1898).",
                },
                {
                    "doi": "10.1/a",
                    "author": "Curie",
                    "title": "On Radioactivity",
                    "year": "1898",
                    "journal": "Comptes Rendus",
                    "volume": "127",
                    "first_page": "1215",
                    "unstructured": "Curie, M. (1898).",
                },
                id="every_documented_field",
            ),
            pytest.param(
                {"DOI": "10.1/a", "year": "", "volume": None},
                {"doi": "10.1/a"},
                id="absent_and_empty_omitted",
            ),
            pytest.param(
                {"key": "ref12", "doi-asserted-by": "publisher"},
                {"key": "ref12"},
                id="bookkeeping_only_falls_back_to_key",
            ),
            pytest.param(
                {"key": "ref12", "DOI": "10.1/a"},
                {"doi": "10.1/a"},
                id="key_omitted_when_other_fields_exist",
            ),
        ],
    )
    def test_format_crossref_reference(self, raw, expected):
        assert graph._format_crossref_reference(raw) == expected


class TestCrossrefReferenceRowsAreTypeChecked:
    """`crossref.get_work` returns the upstream `message` verbatim and only
    guarantees it is a dict. A non-dict reference row reaches
    `_format_crossref_reference` as an `AttributeError` — and, because the body
    was positive-cached, it does so for the whole TTL.
    """

    @pytest.mark.asyncio
    async def test_a_non_dict_row_yields_a_page_not_a_traceback(self, monkeypatch):

        stub_async(
            monkeypatch, crossref, "get_work", {"reference": ["10.1/x", None, 7, {"DOI": "10.1/a"}]}
        )

        result = await graph.get_paper_references("10.1234/x", source="crossref")

        assert result["references"] == [{"doi": "10.1/a"}]

    @pytest.mark.asyncio
    async def test_the_survey_and_the_page_agree_about_the_same_work(self, monkeypatch):
        # Both read the list through `_crossref_refs`, so the count tool can
        # never send an agent to page a source that then raises on it.

        stub_async(monkeypatch, crossref, "get_work", {"reference": ["10.1/x", {"DOI": "10.1/a"}]})
        stub_async(monkeypatch, opencitations, "get_references", {"error": "OpenCitations down"})

        survey = await graph.get_paper_references_count("10.1234/x")
        page = await graph.get_paper_references("10.1234/x", source="crossref")

        assert survey["sources"]["crossref"]["count"] == page["total"] == 1

    @pytest.mark.asyncio
    async def test_a_non_list_reference_field_is_no_references(self, monkeypatch):

        stub_async(monkeypatch, crossref, "get_work", {"reference": "10.1/x"})

        result = await graph.get_paper_references("10.1234/x", source="crossref")

        assert result["total"] == 0
        assert result["references"] == []


class TestGraphEchoesACanonicalDoi:
    """The echoed `doi` is what an agent correlates results by across calls.

    Echoing the raw input gives one paper as many identities as it has
    spellings, all of which share a single cache key — the opposite of the
    `_canonical_id` contract the paper family holds.
    """

    @pytest.fixture(autouse=True)
    def _stub(self, monkeypatch):

        stub_async(monkeypatch, crossref, "get_work", {"reference": []})
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {"references": [], "citations": [], "count": 0},
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"references": [], "citations": [], "count": 0},
        )
        _stub_openalex_work(monkeypatch)

    @pytest.mark.parametrize(
        "spelling",
        ["10.1234/x", "10.1234/X", "doi:10.1234/x", "DOI: 10.1234/x", "https://doi.org/10.1234/X"],
    )
    @pytest.mark.asyncio
    async def test_every_spelling_echoes_one_value(self, spelling):
        for call in (
            graph.get_paper_references_count(spelling),
            graph.get_paper_references(spelling),
            graph.get_paper_citations_count(spelling),
            graph.get_paper_citations(spelling),
        ):
            assert (await call)["doi"] == "10.1234/x"


class TestGraphErrorsCarryAVerdict:
    """Every tool-layer error names whether retrying it can help."""

    @pytest.mark.parametrize(
        ("cr_payload", "oc_payload", "kwargs", "expected_retryable"),
        [
            pytest.param(None, None, {"source": "auto", "page": 2}, False, id="auto_past_page_one"),
            pytest.param(
                {"error": "Crossref 503", "retryable": True},
                {"error": "No references found", "not_found": True},
                {"source": "auto"},
                True,
                id="either_source_retryable",
            ),
            pytest.param(
                {"error": "No record", "not_found": True},
                {"error": "No record", "not_found": True},
                {"source": "auto"},
                False,
                id="both_definitively_absent",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_error_retryable_verdict(
        self, monkeypatch, cr_payload, oc_payload, kwargs, expected_retryable
    ):
        if cr_payload is not None:
            stub_async(monkeypatch, crossref, "get_work", cr_payload)
        if oc_payload is not None:
            stub_async(monkeypatch, opencitations, "get_references", oc_payload)

        result = await graph.get_paper_references("10.1234/x", **kwargs)

        assert result["retryable"] is expected_retryable


class TestGraphForceRefreshThreading:
    """`force_refresh` has to reach every source a tool touches."""

    @pytest.mark.parametrize(
        ("tool", "kwargs", "expected_called"),
        [
            pytest.param(
                graph.get_paper_references_count,
                {},
                {"crossref", "oc_refs"},
                id="references_count",
            ),
            pytest.param(
                graph.get_paper_references,
                {"source": "auto"},
                {"crossref", "oc_refs"},
                id="references_auto",
            ),
            pytest.param(
                graph.get_paper_references,
                {"source": "crossref"},
                {"crossref"},
                id="references_crossref",
            ),
            pytest.param(
                graph.get_paper_references,
                {"source": "opencitations"},
                {"oc_refs"},
                id="references_opencitations",
            ),
            pytest.param(
                graph.get_paper_citations_count,
                {},
                {"oc_cites", "openalex"},
                id="citations_count",
            ),
            pytest.param(
                graph.get_paper_citations,
                {},
                {"oc_cites"},
                id="citations_page",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_force_refresh_reaches_expected_sources(
        self, monkeypatch, tool, kwargs, expected_called
    ):
        recorded = {
            "crossref": stub_async(monkeypatch, crossref, "get_work", {"reference": []}),
            "oc_refs": stub_async(
                monkeypatch, opencitations, "get_references", {"references": [], "count": 0}
            ),
            "oc_cites": stub_async(
                monkeypatch, opencitations, "get_citations", {"citations": [], "count": 0}
            ),
            "openalex": stub_async(
                monkeypatch, openalex, "get_work", {"id": "W1", "cited_by_count": 0}
            ),
        }

        await tool("10.1234/x", force_refresh=True, **kwargs)

        called = {name for name, calls in recorded.items() if calls}
        assert called == expected_called
        for name in expected_called:
            assert recorded[name][0][1]["force_refresh"] is True


class TestGraphSingleSourceErrors:
    """A pinned source has no survivor to fall back on, so its structured error
    is the whole response — and it must arrive with something to do next."""

    @pytest.mark.asyncio
    async def test_crossref_error_names_the_title_search(self, monkeypatch):

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {"error": "No work found on Crossref", "not_found": True},
        )

        result = await graph.get_paper_references("10.1234/x", source="crossref")

        assert result["not_found"] is True
        assert "search_crossref_by_title" in result["suggestion"]
        assert "references" not in result

    @pytest.mark.asyncio
    async def test_the_citations_count_reports_a_failure_per_source(self, monkeypatch):
        """A survey has a survivor, so one source dying is not the whole answer."""

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"error": "OpenCitations 503", "retryable": True},
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_citation_count",
            {"error": "OpenCitations 503", "retryable": True},
        )
        _stub_openalex_work(monkeypatch, {"id": "W1", "cited_by_count": 42})

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"]["opencitations"]["retryable"] is True
        assert result["sources"]["openalex"] == {"count": 42}
        # Null, not 0: `count` is what get_paper_citations pages, and it failed.
        assert result["count"] is None

    @pytest.mark.asyncio
    async def test_a_providers_own_suggestion_is_forwarded(self, monkeypatch):

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"error": "nope", "suggestion": "Do this instead."},
        )
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"]["opencitations"]["suggestion"] == "Do this instead."


class TestPartialFailureBothDirections:
    """`partial_failure` names whichever source died, and is omitted when both answer."""

    @pytest.mark.parametrize(
        ("cr_payload", "oc_payload", "expected_source", "expected_partial"),
        [
            pytest.param(
                {"reference": [{"DOI": "10.1/a"}]},
                {"error": "OpenCitations 503", "retryable": True},
                "crossref",
                {"source": "opencitations", "error": "OpenCitations 503", "retryable": True},
                id="opencitations_failed",
            ),
            pytest.param(
                {"error": "Crossref 503", "retryable": True},
                {"references": [], "count": 0},
                "opencitations",
                {"source": "crossref", "error": "Crossref 503", "retryable": True},
                id="crossref_failed",
            ),
            pytest.param(
                {"reference": [{"DOI": "10.1/a"}]},
                {"references": [], "count": 0},
                "crossref",
                None,
                id="both_answered",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_partial_failure_reporting(
        self, monkeypatch, cr_payload, oc_payload, expected_source, expected_partial
    ):
        stub_async(monkeypatch, crossref, "get_work", cr_payload)
        stub_async(monkeypatch, opencitations, "get_references", oc_payload)

        result = await graph.get_paper_references("10.1234/x")

        assert result["_source"] == expected_source
        if expected_partial is None:
            assert "partial_failure" not in result
        else:
            assert result["partial_failure"] == expected_partial


class TestHysteresisBoundary:
    """`_CROSSREF_HYSTERESIS` is the policy: OpenCitations takes over only on a
    material margin. The exact edge is what a "simplify this to oc > cr" edit
    would move."""

    @staticmethod
    def _stub(monkeypatch, cr_count, oc_count):

        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            {"reference": [{"DOI": f"10.1/{i}"} for i in range(cr_count)]},
        )
        stub_async(
            monkeypatch,
            opencitations,
            "get_references",
            {
                "references": [{"doi": f"10.2/{i}"} for i in range(oc_count)],
                "count": oc_count,
            },
        )

    @pytest.mark.parametrize(
        ("cr_count", "oc_count", "expected"),
        [
            (10, 12, "crossref"),  # exactly at the margin — not material
            (10, 13, "opencitations"),  # one past it
            (0, 0, "crossref"),  # nothing either way: richer shape wins
            (0, 1, "opencitations"),  # any coverage beats none
        ],
    )
    @pytest.mark.asyncio
    async def test_the_margin_decides(self, monkeypatch, cr_count, oc_count, expected):
        self._stub(monkeypatch, cr_count, oc_count)

        result = await graph.get_paper_references("10.1234/x")

        assert result["_source"] == expected


# ---------------------------------------------------------------------------
# get_paper_citations: forward-compatible source parameter
# ---------------------------------------------------------------------------


class TestCitationsDispatch:
    """OpenCitations is the only source of incoming citations, so this tool
    takes no `source` parameter — a one-value knob is noise. One would be
    reintroduced if a second citation source ever shipped."""

    @pytest.mark.asyncio
    async def test_auto_dispatches_to_opencitations(self, monkeypatch):

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"citations": [{"doi": "10.x/a"}], "count": 1},
        )

        result = await graph.get_paper_citations("10.1234/x")
        assert result["_source"] == "opencitations"
        assert result["total"] == 1

    @pytest.mark.asyncio
    async def test_source_parameter_defaults_to_opencitations(self):
        import inspect

        params = inspect.signature(graph.get_paper_citations).parameters
        assert params["source"].default == "opencitations"
        assert params["sort"].default == "cited_by_count"

    @pytest.mark.asyncio
    async def test_a_provider_error_reaches_the_agent_with_a_suggestion(self, monkeypatch):
        # OpenCitations is the only source of incoming citations, so there is
        # no survivor: its error is the whole response, and a retryable one
        # must stay flagged as such rather than reading as an empty page.

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"error": "OpenCitations is unreachable", "retryable": True},
        )

        result = await graph.get_paper_citations("10.1234/x")

        assert result["retryable"] is True
        assert "suggestion" in result
        assert "citations" not in result

    @pytest.mark.asyncio
    async def test_count_missing_count_key_is_zero(self, monkeypatch):
        # If a success response ever lacks the 'count' key, the count tool
        # must degrade to 0 rather than KeyError into a raw 500.

        stub_async(monkeypatch, opencitations, "get_citations", {"citations": []})
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("10.1234/x")
        assert result["count"] == 0


class TestSourceErrorForwarding:
    """``_source_error`` embeds a provider error inside a multi-source response."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            pytest.param(
                {
                    "error": "Local backpressure: ...",
                    "retryable": True,
                    "backpressure": True,
                    "max_concurrency": 5,
                    "retry_after_seconds": 0.5,
                },
                {
                    "error": "Local backpressure: ...",
                    "retryable": True,
                    "backpressure": True,
                    "max_concurrency": 5,
                    "retry_after_seconds": 0.5,
                },
                id="retry_after_and_backpressure",
            ),
            pytest.param(
                {"error": "No work found", "not_found": True},
                {"error": "No work found", "not_found": True},
                id="not_found",
            ),
            pytest.param(
                {"error": "x", "results": [1, 2, 3], "doi": "10.1/x"},
                {"error": "x"},
                id="drops_unrelated_payload",
            ),
            pytest.param(
                {"error": "x", "suggestion": "Try the other source."},
                {"error": "x", "suggestion": "Try the other source."},
                id="forwards_suggestion",
            ),
        ],
    )
    def test_source_error_projection(self, raw, expected):
        assert graph._source_error(raw) == expected

    def test_the_allowlist_covers_every_key_http_can_emit(self):
        """`_source_error` projects an allowlist, so a classification key added
        to `http` is dropped from every multi-source response — silently, since
        an absent key looks exactly like an inapplicable one. Nothing else
        couples the two, so this is the coupling.
        """
        import httpx

        from academic_tools_mcp.net import http

        request = httpx.Request("GET", "https://example.test/works/10.1/x")

        def status_error(code, headers=None):
            return httpx.HTTPStatusError(
                "boom",
                request=request,
                response=httpx.Response(code, request=request, headers=headers or {}),
            )

        produced = [
            http.not_found("gone"),
            http.parse_error_dict("Crossref"),
            http.error_dict(
                "Crossref", http.LocalBackpressureError("Crossref", pending=5, max_pending=5)
            ),
            http.error_dict(
                "Crossref",
                http.LocalBackpressureError(
                    "Crossref", pending=5, max_pending=5, min_gap_seconds=3.0
                ),
            ),
            http.error_dict("Crossref", status_error(429, {"Retry-After": "7"})),
            http.error_dict("Crossref", status_error(503)),
            http.error_dict("Crossref", status_error(418)),
            http.error_dict("Crossref", httpx.TimeoutException("slow", request=request)),
            http.error_dict("Crossref", httpx.RequestError("dns", request=request)),
        ]

        emitted = {key for err in produced for key in err}
        unforwarded = emitted - set(graph._FORWARDED_ERROR_KEYS)

        assert not unforwarded, (
            f"http can emit {sorted(unforwarded)}, which _source_error would drop — "
            "add them to _FORWARDED_ERROR_KEYS or decide deliberately not to forward them"
        )
        # And each forwarded key survives the projection intact.
        for err in produced:
            assert graph._source_error(err) == err


class TestCitationsCountSurvey:
    """An OpenCitations zero cannot distinguish "unindexed" from "uncited"; the
    OpenAlex tally beside it is what tells an agent which it is reading.
    """

    @staticmethod
    def _stub(monkeypatch, *, oc, oa, oc_count=None):

        stub_async(monkeypatch, opencitations, "get_citations", oc)
        stub_async(
            monkeypatch,
            opencitations,
            "get_citation_count",
            oc_count if oc_count is not None else {"error": "count down"},
        )
        stub_async(monkeypatch, openalex, "get_work", oa)

    @pytest.mark.asyncio
    async def test_reports_both_sources(self, monkeypatch):
        self._stub(
            monkeypatch,
            oc={"citations": [], "count": 0},
            oa={"id": "W1", "cited_by_count": 84352},
        )

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"] == {
            "opencitations": {"count": 0},
            "openalex": {"count": 84352},
        }

    @pytest.mark.asyncio
    async def test_the_top_level_count_stays_opencitations(self, monkeypatch):
        """It is the number get_paper_citations pages; OpenAlex cannot serve those
        rows, so reporting its larger tally here would send an agent to page a
        list that is empty."""
        self._stub(
            monkeypatch,
            oc={"citations": [], "count": 3},
            oa={"id": "W1", "cited_by_count": 84352},
        )

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["count"] == 3

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"citations": [{"doi": f"10.9/{i}"} for i in range(3)], "count": 3},
        )
        page = await graph.get_paper_citations("10.1234/x")

        assert page["total"] == result["count"]

    @pytest.mark.asyncio
    async def test_an_openalex_failure_leaves_the_pageable_count_intact(self, monkeypatch):
        self._stub(
            monkeypatch,
            oc={"citations": [], "count": 5},
            oa={"error": "No work found", "not_found": True},
        )

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["count"] == 5
        assert result["sources"]["openalex"]["not_found"] is True
        assert result["sources"]["opencitations"] == {"count": 5}

    @pytest.mark.parametrize("value", [None, "84352", {}, []])
    @pytest.mark.asyncio
    async def test_a_non_int_tally_degrades_to_none(self, monkeypatch, value):
        """`cited_by_count` is untyped JSON, so it is guarded rather than trusted."""
        self._stub(
            monkeypatch,
            oc={"citations": [], "count": 0},
            oa={"id": "W1", "cited_by_count": value},
        )

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"]["openalex"] == {"count": None}

    @pytest.mark.asyncio
    async def test_both_failing_still_reports_per_source(self, monkeypatch):
        """Mirrors get_paper_references_count: the survey has no whole-response error."""
        self._stub(
            monkeypatch,
            oc={"error": "OpenCitations 503", "retryable": True},
            oa={"error": "OpenAlex 503", "retryable": True},
        )

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["count"] is None
        assert result["sources"]["opencitations"]["retryable"] is True
        assert result["sources"]["openalex"]["retryable"] is True


class TestGraphToolsAcceptAnthologyIds:
    """An Anthology ID trades for its DOI through the paper's Anthology record."""

    @pytest.mark.asyncio
    async def test_an_anthology_id_resolves_to_its_doi(self, monkeypatch):
        stub_async(
            monkeypatch,
            acl,
            "get_paper",
            {"anthology_id": "P16-1160", "doi": "10.18653/v1/P16-1160"},
        )
        calls = stub_async(monkeypatch, opencitations, "get_citations", {"count": 3})
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("https://aclanthology.org/P16-1160/")

        assert result["doi"] == "10.18653/v1/p16-1160"
        assert [args[0] for args, _ in calls] == ["10.18653/v1/p16-1160"]

    @pytest.mark.parametrize(
        ("anthology_id", "acl_payload", "expected_flag", "expected_in_error", "suggestion_check"),
        [
            pytest.param(
                "W04-1013",
                {"anthology_id": "W04-1013", "doi": None},
                "not_found",
                "W04-1013 has no DOI",
                None,
                id="no_doi",
            ),
            pytest.param(
                "W04-1013",
                {"error": "ACL Anthology: timeout", "retryable": True},
                "retryable",
                None,
                "starts_retry",
                id="transient_failure",
            ),
            pytest.param(
                "W04-9999",
                {"error": "No ACL Anthology paper: W04-9999", "not_found": True},
                "not_found",
                None,
                "no_retry",
                id="unknown_id",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_anthology_id_error_branches(
        self,
        monkeypatch,
        anthology_id,
        acl_payload,
        expected_flag,
        expected_in_error,
        suggestion_check,
    ):
        stub_async(monkeypatch, acl, "get_paper", acl_payload)

        result = await graph.get_paper_citations_count(anthology_id)

        assert result[expected_flag] is True
        assert "suggestion" in result
        if expected_flag == "retryable":
            assert "not_found" not in result
        if expected_in_error is not None:
            assert expected_in_error in result["error"]
        if suggestion_check == "starts_retry":
            assert result["suggestion"].startswith("Retry")
        elif suggestion_check == "no_retry":
            assert "Retry" not in result["suggestion"]


# ---------------------------------------------------------------------------
# The count-endpoint fallback
# ---------------------------------------------------------------------------


class TestCountEndpointFallback:
    """OpenCitations times out or 504s on the most-cited works, at either endpoint.
    A 38-byte tally beats no answer for choosing a source — but it cannot be paged,
    so it says so.
    """

    @staticmethod
    def _stub(monkeypatch, *, edges, tally, direction):
        """Stub one direction's list getter and its tally getter."""
        seen: list[str] = []
        list_name, count_name = {
            "references": ("get_references", "get_reference_count"),
            "citations": ("get_citations", "get_citation_count"),
        }[direction]
        stub_async(
            monkeypatch, opencitations, list_name, lambda *a, **kw: (seen.append("edges"), edges)[1]
        )
        stub_async(
            monkeypatch,
            opencitations,
            count_name,
            lambda *a, **kw: (seen.append("tally"), tally)[1],
        )
        return seen

    @staticmethod
    def _stub_crossref(monkeypatch):

        stub_async(monkeypatch, crossref, "get_work", {"reference": []})

    @pytest.mark.asyncio
    async def test_a_timed_out_reference_list_still_yields_a_count(self, monkeypatch):
        seen = self._stub(
            monkeypatch,
            edges={"error": "OpenCitations request timed out.", "retryable": True},
            tally={"count": 68421},
            direction="references",
        )
        self._stub_crossref(monkeypatch)

        result = await graph.get_paper_references_count("10.1234/x")

        assert result["sources"]["opencitations"] == {"count": 68421, "pageable": False}
        assert seen == ["edges", "tally"]

    @pytest.mark.asyncio
    async def test_a_timed_out_citation_list_still_yields_a_count(self, monkeypatch):
        self._stub(
            monkeypatch,
            edges={"error": "OpenCitations server error (HTTP 504).", "retryable": True},
            tally={"count": 68421},
            direction="citations",
        )
        _stub_openalex_work(monkeypatch, {"id": "W1", "cited_by_count": 70000})

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"]["opencitations"] == {"count": 68421, "pageable": False}
        # Still OpenCitations' own number, which is what `count` is documented to be.
        assert result["count"] == 68421
        # Beside the count it qualifies, not only on the nested row.
        assert result["pageable"] is False
        assert result["sources"]["openalex"] == {"count": 70000}

    @pytest.mark.asyncio
    async def test_the_happy_path_spends_no_second_request(self, monkeypatch):
        seen = self._stub(
            monkeypatch,
            edges={"citations": [], "count": 3},
            tally={"count": 999},
            direction="citations",
        )
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("10.1234/x")

        assert result["sources"]["opencitations"] == {"count": 3}
        assert "pageable" not in result["sources"]["opencitations"]
        # The row stays bare; the top-level flag is the one an agent always reads.
        assert result["pageable"] is True
        assert seen == ["edges"]

    @pytest.mark.parametrize(
        "edges",
        [
            {"error": "No citations found on OpenCitations for DOI: x", "not_found": True},
            {"error": "OpenCitations HTTP 400: bad id"},
        ],
    )
    @pytest.mark.asyncio
    async def test_a_definitive_or_unclassified_failure_is_not_retried(self, monkeypatch, edges):
        """Gated on ``retryable is True``, so neither a miss nor an unclassified 4xx
        spends a request asking again for what upstream already refused."""
        seen = self._stub(monkeypatch, edges=edges, tally={"count": 5}, direction="citations")
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("10.1234/x")

        assert seen == ["edges"]
        assert result["sources"]["opencitations"]["error"] == edges["error"]
        assert result["count"] is None
        # A null count is not a pageable one.
        assert result["pageable"] is False

    @pytest.mark.asyncio
    async def test_both_endpoints_failing_reports_the_lists_error(self, monkeypatch):
        """The list is the error the agent asked for, and both carry the same verdict."""
        self._stub(
            monkeypatch,
            edges={"error": "OpenCitations 504", "retryable": True, "retry_after_seconds": 30.0},
            tally={"error": "OpenCitations 504 again", "retryable": True},
            direction="citations",
        )
        _stub_openalex_work(monkeypatch)

        result = await graph.get_paper_citations_count("10.1234/x")

        row = result["sources"]["opencitations"]
        assert row["error"] == "OpenCitations 504"
        assert row["retryable"] is True
        assert row["retry_after_seconds"] == 30.0
        assert result["count"] is None

    @pytest.mark.asyncio
    async def test_force_refresh_reaches_the_fallback(self, monkeypatch):
        stub_async(
            monkeypatch, opencitations, "get_citations", {"error": "timed out", "retryable": True}
        )
        tally_calls = stub_async(monkeypatch, opencitations, "get_citation_count", {"count": 1})
        _stub_openalex_work(monkeypatch)

        await graph.get_paper_citations_count("10.1234/x", force_refresh=True)

        assert tally_calls[0][1]["force_refresh"] is True

    @pytest.mark.asyncio
    async def test_the_page_tool_never_falls_back(self, monkeypatch):
        """`_page` slices the list it was handed, so a tally cannot stand in for one."""
        seen = self._stub(
            monkeypatch,
            edges={"error": "timed out", "retryable": True},
            tally={"count": 68421},
            direction="citations",
        )

        result = await graph.get_paper_citations("10.1234/x")

        assert seen == ["edges"]
        assert result["retryable"] is True


class TestGraphToolsAcceptWorkIds:
    """The graph tools hand out an ``openalex`` id on every row, including the rows
    that carry no ``doi`` — so they have to take one back."""

    @pytest.mark.asyncio
    async def test_a_work_id_resolves_to_its_doi(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W4312223440"},
        )
        calls = stub_async(
            monkeypatch, opencitations, "get_citations", {"citations": [], "count": 0}
        )

        result = await graph.get_paper_citations("openalex:W4312223440")

        assert [args[0] for args, _ in calls] == ["10.1234/x"]
        assert result["doi"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_a_work_id_with_no_doi_is_refused_before_a_request(self, monkeypatch):

        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": None, "openalex_id": "https://openalex.org/W1"},
        )
        stub_async_fail(monkeypatch, opencitations, "get_citations", "must not reach OpenCitations")

        result = await graph.get_paper_citations("W4312223440")

        assert result["not_found"] is True


class TestOpenAlexCitationsPaging:
    @pytest.mark.asyncio
    async def test_pages_citing_works_for_doi_with_sort(self, monkeypatch):
        _stub_openalex_work(
            monkeypatch,
            work={"id": "https://openalex.org/W4312223440", "cited_by_count": 50000},
        )
        calls = stub_async(
            monkeypatch,
            openalex,
            "get_citing_works",
            {
                "total_results": 50000,
                "items": [
                    {
                        "id": "https://openalex.org/W1111111111",
                        "doi": "https://doi.org/10.1234/citing1",
                        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/12345678"},
                        "title": "Big Followup",
                        "authorships": [{"author": {"display_name": "Alice Smith"}}],
                        "publication_year": 2025,
                        "cited_by_count": 300,
                        "open_access": {"is_oa": True},
                    }
                ],
            },
        )

        result = await graph.get_paper_citations(
            "10.1234/x", source="openalex", page=2, page_size=10, sort="publication_date"
        )

        assert calls == [
            (("W4312223440",), {"page": 2, "per_page": 10, "sort": "publication_date"})
        ]
        assert result["_source"] == "openalex"
        assert result["doi"] == "10.1234/x"
        assert result["total"] == 50000
        assert result["has_more"] is True
        assert result["citations"] == [
            {
                "doi": "10.1234/citing1",
                "openalex_id": "https://openalex.org/W1111111111",
                "pmid": "12345678",
                "pmcid": None,
                "arxiv_id": None,
                "title": "Big Followup",
                "first_author": "Alice Smith",
                "author_count": 1,
                "publication_year": 2025,
                "cited_by_count": 300,
                "is_oa": True,
            }
        ]

    @pytest.mark.asyncio
    async def test_supports_doi_less_openalex_work_id_directly(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
        )
        calls = stub_async(
            monkeypatch,
            openalex,
            "get_citing_works",
            {"total_results": 1, "items": [{"id": "https://openalex.org/W2", "title": "C"}]},
        )

        result = await graph.get_paper_citations("W4312223440", source="openalex")
        assert calls[0][0] == ("W4312223440",)
        assert result["_source"] == "openalex"
        assert result["doi"] == "w4312223440"
        assert result["has_more"] is False
        assert len(result["citations"]) == 1

    @pytest.mark.asyncio
    async def test_transient_opencitations_error_suggests_openalex(self, monkeypatch):

        stub_async(
            monkeypatch,
            opencitations,
            "get_citations",
            {"error": "OpenCitations 504", "retryable": True},
        )

        result = await graph.get_paper_citations("10.1234/x")
        assert "source='openalex'" in result["suggestion"]
