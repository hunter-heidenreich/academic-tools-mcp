"""Tests for the search tools in ``tools/search.py``.

Covers the slim hit shape, parameter threading to each provider, the
error contract, and ``find_in_paper``.
"""

import pytest

from academic_tools_mcp import corpus
from academic_tools_mcp.providers import arxiv, crossref, openalex, openreview
from academic_tools_mcp.tools import search
from academic_tools_mcp.tools.search import SEARCH_YEAR_MAX, SEARCH_YEAR_MIN
from tests.helpers.conversion_fakes import seed_markdown as _seed_markdown
from tests.helpers.provider_fakes import stub_async, stub_async_fail

# ---------------------------------------------------------------------------
# Slim search hits: author_count, item shaping, and envelope parity
# ---------------------------------------------------------------------------


class TestSearchShapingAndEnvelope:
    """Slim search responses drop full author lists while surfacing ``author_count``,
    ``first_author``, and a uniform ``{total_results, result_count, results}`` envelope.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            pytest.param(
                {
                    "id": "http://arxiv.org/abs/2301.00001v1",
                    "title": "Tiny paper",
                    "published": "2023-04-05T00:00:00Z",
                    "authors": [{"name": "Jane Doe"}, {"name": "John Roe"}],
                },
                {
                    "arxiv_id": "2301.00001v1",
                    "published_year": 2023,
                    "author_count": 2,
                    "first_author": "Jane Doe",
                },
                id="two_authors_and_bare_id",
            ),
            pytest.param(
                {
                    "id": "http://arxiv.org/abs/2301.99999",
                    "title": "Authorless oddity",
                    "published": "2023-01-01T00:00:00Z",
                    "authors": [],
                },
                {"author_count": 0, "first_author": None},
                id="zero_authors",
            ),
            pytest.param(
                {
                    "id": "http://arxiv.org/abs/2301.1",
                    "title": "T",
                    "published": "\u00b2\u2070\u00b2\u00b3-01-01",
                    "authors": [],
                },
                {"published_year": None},
                id="superscript_year_degrades",
            ),
        ],
    )
    async def test_search_arxiv_item_shaping(self, monkeypatch, entry, expected):
        stub_async(monkeypatch, arxiv, "search_papers", {"total_results": 1, "entries": [entry]})

        hit = (await search.search_arxiv("anything"))["results"][0]
        for key, value in expected.items():
            assert hit[key] == value

    @pytest.mark.asyncio
    async def test_search_arxiv_response_shape_matches_crossref(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "search_papers", {"total_results": 0, "entries": []})
        stub_async(monkeypatch, crossref, "search_works", {"items": [], "total_results": 0})

        arxiv_result = await search.search_arxiv("anything")
        crossref_result = await search.search_crossref_by_title("anything")
        assert set(arxiv_result.keys()) == {"total_results", "result_count", "results"}
        assert set(crossref_result.keys()) == set(arxiv_result.keys())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "attr", "payload", "tool", "expected_total"),
        [
            pytest.param(
                arxiv,
                "search_papers",
                {
                    "total_results": 50000,
                    "entries": [
                        {
                            "id": "http://arxiv.org/abs/2301.00001v1",
                            "title": "One of many",
                            "published": "2023-01-01T00:00:00Z",
                            "authors": [{"name": "Jane Doe"}],
                        }
                    ],
                },
                search.search_arxiv,
                50000,
                id="arxiv",
            ),
            pytest.param(
                crossref,
                "search_works",
                {
                    "items": [
                        {
                            "DOI": "10.1234/x",
                            "title": ["One of many"],
                            "author": [{"given": "Jane", "family": "Doe"}],
                            "published-online": {"date-parts": [[2023]]},
                        }
                    ],
                    "total_results": 312,
                },
                search.search_crossref_by_title,
                312,
                id="crossref",
            ),
        ],
    )
    async def test_total_vs_result_count(
        self, monkeypatch, provider, attr, payload, tool, expected_total
    ):
        stub_async(monkeypatch, provider, attr, payload)

        result = await tool("anything")
        assert result["total_results"] == expected_total
        assert result["result_count"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "attr", "payload", "tool"),
        [
            pytest.param(arxiv, "search_papers", {"entries": []}, search.search_arxiv, id="arxiv"),
            pytest.param(
                crossref,
                "search_works",
                {"items": []},
                search.search_crossref_by_title,
                id="crossref",
            ),
            pytest.param(
                openalex,
                "search_works",
                {"items": [], "total_results": None},
                search.search_openalex,
                id="openalex_works",
            ),
            pytest.param(
                openalex,
                "search_authors",
                {"items": [], "total_results": None},
                search.search_authors,
                id="openalex_authors",
            ),
            pytest.param(
                openalex,
                "autocomplete",
                {"items": [], "total_results": None},
                search.autocomplete_openalex,
                id="openalex_autocomplete",
            ),
        ],
    )
    async def test_missing_total_results_defaults_to_zero(
        self, monkeypatch, provider, attr, payload, tool
    ):
        stub_async(monkeypatch, provider, attr, payload)

        result = await tool("anything")
        assert result["total_results"] == 0
        assert result["result_count"] == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("item", "expected"),
        [
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["Null date-parts"],
                    "published-online": {"date-parts": None},
                },
                {"year": None},
                id="date_parts_none",
            ),
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["Empty date-parts"],
                    "published-print": {"date-parts": []},
                },
                {"year": None},
                id="date_parts_empty",
            ),
            pytest.param(
                {
                    "DOI": "10.1101/2024.05.01.123",
                    "title": ["A preprint"],
                    "author": [{"given": "Jane", "family": "Doe"}],
                    "posted": {"date-parts": [[2024, 5]]},
                },
                {"year": 2024},
                id="year_from_posted",
            ),
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["Big collaboration paper"],
                    "author": [{"name": "The ATLAS Collaboration"}],
                    "published-online": {"date-parts": [[2023]]},
                },
                {"first_author": "The ATLAS Collaboration", "author_count": 1},
                id="org_first_author",
            ),
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["Some title"],
                    "author": [
                        {"given": "Jane", "family": "Doe"},
                        {"given": "John", "family": "Roe"},
                        {"given": "Alice", "family": "Smith"},
                    ],
                    "published-online": {"date-parts": [[2023]]},
                },
                {"first_author": "Jane Doe", "author_count": 3},
                id="author_count",
            ),
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["No-author edge case"],
                    "published-online": {"date-parts": [[2023]]},
                },
                {"first_author": None, "author_count": 0},
                id="missing_author_field",
            ),
            pytest.param(
                {
                    "DOI": "10.1234/x",
                    "title": ["Mixed rows"],
                    "author": ["Jane Doe", {"given": "John", "family": "Roe"}],
                },
                {"first_author": "John Roe", "author_count": 1},
                id="non_dict_author_row_filtered",
            ),
        ],
    )
    async def test_search_crossref_item_shaping(self, monkeypatch, item, expected):
        stub_async(monkeypatch, crossref, "search_works", {"items": [item]})

        hit = (await search.search_crossref_by_title("anything"))["results"][0]
        for key, value in expected.items():
            assert hit[key] == value


class TestSearchParameterThreading:
    """Every search parameter and default must reach its underlying provider."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "attr", "stub_result", "tool", "call_args", "call_kwargs", "expected_call"),
        [
            pytest.param(
                arxiv,
                "search_papers",
                {"total_results": 0, "entries": []},
                search.search_arxiv,
                ("x",),
                {"max_results": 1},
                (
                    ("x",),
                    {
                        "max_results": 1,
                        "start": 0,
                        "sort_by": "relevance",
                        "sort_order": "descending",
                    },
                ),
                id="arxiv_min_bound",
            ),
            pytest.param(
                arxiv,
                "search_papers",
                {"total_results": 0, "entries": []},
                search.search_arxiv,
                ("x",),
                {"max_results": arxiv.MAX_SEARCH_RESULTS},
                (
                    ("x",),
                    {
                        "max_results": arxiv.MAX_SEARCH_RESULTS,
                        "start": 0,
                        "sort_by": "relevance",
                        "sort_order": "descending",
                    },
                ),
                id="arxiv_max_bound",
            ),
            pytest.param(
                arxiv,
                "search_papers",
                {"total_results": 0, "entries": []},
                search.search_arxiv,
                ("x",),
                {"max_results": 10, "page": 3, "sort_by": "submitted", "sort_order": "ascending"},
                (
                    ("x",),
                    {
                        "max_results": 10,
                        "start": 20,
                        "sort_by": "submitted",
                        "sort_order": "ascending",
                    },
                ),
                id="arxiv_page_and_sort",
            ),
            pytest.param(
                arxiv,
                "search_papers",
                {"total_results": 0, "entries": []},
                search.search_arxiv,
                ("x",),
                {},
                (
                    ("x",),
                    {
                        "max_results": 10,
                        "start": 0,
                        "sort_by": "relevance",
                        "sort_order": "descending",
                    },
                ),
                id="arxiv_defaults",
            ),
            pytest.param(
                crossref,
                "search_works",
                {"items": [], "total_results": 0},
                search.search_crossref_by_title,
                ("attention",),
                {"year": 2017, "max_results": 20},
                (("attention",), {"year": 2017, "rows": 20}),
                id="crossref_year_and_rows",
            ),
            pytest.param(
                crossref,
                "search_works",
                {"items": [], "total_results": 0},
                search.search_crossref_by_title,
                ("anything",),
                {},
                (("anything",), {"year": None, "rows": 5}),
                id="crossref_defaults",
            ),
            pytest.param(
                openalex,
                "search_works",
                {"items": [], "total_results": 0},
                search.search_openalex,
                ("deep learning",),
                {"year": 2020, "max_results": 25},
                (
                    ("deep learning",),
                    {
                        "year": 2020,
                        "from_year": None,
                        "to_year": None,
                        "author_id": None,
                        "is_oa": None,
                        "sort": "relevance",
                        "page": 1,
                        "rows": 25,
                    },
                ),
                id="openalex_works_year_and_rows",
            ),
            pytest.param(
                openalex,
                "search_authors",
                {"items": [], "total_results": 0},
                search.search_authors,
                ("Ada Lovelace",),
                {"max_results": 25},
                (("Ada Lovelace",), {"rows": 25}),
                id="openalex_authors_rows",
            ),
            pytest.param(
                openalex,
                "search_authors",
                {"items": [], "total_results": 0},
                search.search_authors,
                ("q",),
                {},
                (("q",), {"rows": 10}),
                id="openalex_authors_defaults",
            ),
        ],
    )
    async def test_parameter_threading_and_defaults(
        self, monkeypatch, provider, attr, stub_result, tool, call_args, call_kwargs, expected_call
    ):
        calls = stub_async(monkeypatch, provider, attr, stub_result)

        await tool(*call_args, **call_kwargs)
        assert calls == [expected_call]


class TestSearchErrorContract:
    """An errored search never leaks a partial result list, and its advice
    must not argue with the retry verdict it rides beside.
    """

    @pytest.mark.asyncio
    async def test_a_page_past_arxivs_window_is_told_to_narrow_not_rewrite(self, monkeypatch):
        """The query is fine; paging further is what cannot work."""
        stub_async_fail(
            monkeypatch, arxiv, "_throttled_get", "a page past the window must not reach arXiv"
        )

        page = arxiv.MAX_SEARCH_WINDOW // arxiv.MAX_SEARCH_RESULTS + 1
        result = await search.search_arxiv("x", max_results=arxiv.MAX_SEARCH_RESULTS, page=page)

        assert result["retryable"] is False
        assert result["beyond_window"] is True
        assert "Narrow the query" in result["suggestion"]


# ---------------------------------------------------------------------------
# find_in_paper: error contract + happy path
# ---------------------------------------------------------------------------


class TestFindInPaper:
    """find_in_paper scans one converted paper's markdown. It must error
    cleanly (with a suggestion, like every other tool here) when the paper
    isn't converted, and return positioned hits when it is.
    """

    @pytest.mark.asyncio
    async def test_unconverted_paper_errors_with_suggestion(self):
        # No markdown on disk for this identifier — the response must carry
        # both an `error` and a `suggestion`, matching the {error, suggestion}
        # contract the rest of the search tools honour.
        result = await search.find_in_paper("2301.00001", "anything")
        assert "error" in result
        assert "suggestion" in result

    @pytest.mark.asyncio
    async def test_finds_substring_in_converted_paper(self):
        # Seed a converted-markdown file at the path find_in_paper resolves
        # to, then assert it locates the query and returns positioned hits.
        _seed_markdown(
            "arxiv",
            "2301.00001",
            "# Title\n\n## Introduction\n\nWe study variational dropout here.\n",
        )

        result = await search.find_in_paper("2301.00001", "variational dropout")
        assert result["result_count"] == 1
        assert result["truncated"] is False
        hit = result["results"][0]
        assert hit["section"] == "Introduction"
        assert "char_offset" in hit

    @pytest.mark.asyncio
    async def test_case_sensitive_and_whole_words_reach_the_scanner(self):
        # Both flags were exercised only against papers.find_in_markdown, so
        # the kwarg wiring through the tool was unverified.
        _seed_markdown("arxiv", "2301.00002", "# T\n\n## Intro\n\nA subset of the Set of sets.\n")

        loose = await search.find_in_paper("2301.00002", "set")
        assert loose["result_count"] == 3  # subset, Set, sets

        whole = await search.find_in_paper("2301.00002", "set", whole_words=True)
        assert [h["match"] for h in whole["results"]] == ["Set"]

        cased = await search.find_in_paper("2301.00002", "Set", case_sensitive=True)
        assert [h["match"] for h in cased["results"]] == ["Set"]

    @pytest.mark.asyncio
    async def test_the_echoed_identifier_is_canonical(self):
        """One markdown file must not answer to two identities.

        Every other tool that echoes an identifier canonicalizes it first —
        `_canonical_id` on the paper family, `doi` on the graph tools.
        """
        _seed_markdown("arxiv", "2301.00003v2", "# T\n\n## Intro\n\ndropout.\n")

        for spelling in ("2301.00003v2", "arXiv:2301.00003v2"):
            result = await search.find_in_paper(spelling, "dropout")
            assert result["paper_identifier"] == "2301.00003v2"

    @pytest.mark.asyncio
    async def test_truncated_is_true_when_more_matches_exist(self):
        _seed_markdown("arxiv", "2301.00004", "# T\n\n## Intro\n\ndropout dropout dropout.\n")

        capped = await search.find_in_paper("2301.00004", "dropout", max_results=2)
        assert capped["result_count"] == 2
        assert capped["truncated"] is True

    @pytest.mark.asyncio
    async def test_normalize_matches_accented_text(self):
        _seed_markdown(
            "arxiv", "2301.55556", "## References\n\nWork by Gutiérrez on the café method.\n"
        )

        plain = await search.find_in_paper(identifier="2301.55556", query="Gutierrez")
        assert plain["result_count"] == 0

        folded = await search.find_in_paper(
            identifier="2301.55556", query="Gutierrez", normalize=True
        )
        assert folded["result_count"] == 1
        assert folded["results"][0]["match"] == "Gutiérrez"


class TestSearchOpenalex:
    """The broad discovery tool: OpenAlex is the primary metadata provider and
    was the only one with no search of its own.
    """

    @staticmethod
    def _work(doi="https://doi.org/10.1234/x", **over):
        return {
            "id": "https://openalex.org/W1",
            "doi": doi,
            "title": "A Great Work",
            "publication_year": 2020,
            "cited_by_count": 42,
            "open_access": {"is_oa": True},
            "authorships": [
                {"author": {"display_name": "Ada Lovelace"}},
                {"author": {"display_name": "Alan Turing"}},
            ],
            **over,
        }

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        stub_async(
            monkeypatch, openalex, "search_works", {"items": [self._work()], "total_results": 4242}
        )

        result = await search.search_openalex("attention")

        assert result["total_results"] == 4242
        assert result["result_count"] == 1
        assert result["results"] == [
            {
                "doi": "10.1234/x",
                "openalex_id": "https://openalex.org/W1",
                "pmid": None,
                "pmcid": None,
                "arxiv_id": None,
                "title": "A Great Work",
                "first_author": "Ada Lovelace",
                "author_count": 2,
                "publication_year": 2020,
                "cited_by_count": 42,
                "is_oa": True,
            }
        ]

    @pytest.mark.asyncio
    async def test_the_author_list_is_omitted_but_counted(self, monkeypatch):
        """A consortium paper would otherwise balloon the triage response."""
        many = [{"author": {"display_name": f"A{i}"}} for i in range(3000)]
        stub_async(
            monkeypatch,
            openalex,
            "search_works",
            {"items": [self._work(authorships=many)], "total_results": 1},
        )

        hit = (await search.search_openalex("q"))["results"][0]

        assert hit["author_count"] == 3000
        assert "authors" not in hit


class TestSearchYearBounds:
    """Both search tools declare a generous publication-year range."""

    @pytest.mark.parametrize(
        ("tool", "provider"),
        [("search_crossref_by_title", crossref), ("search_openalex", openalex)],
    )
    @pytest.mark.parametrize("year", [SEARCH_YEAR_MIN, 1665, 2026, SEARCH_YEAR_MAX])
    @pytest.mark.asyncio
    async def test_the_whole_declared_range_reaches_the_provider(
        self, monkeypatch, tool, provider, year
    ):
        """1665 is the Philosophical Transactions' first volume — both indexes carry it."""
        calls = stub_async(monkeypatch, provider, "search_works", {"items": [], "total_results": 0})

        await getattr(search, tool)("anything", year=year)
        assert calls[0][1]["year"] == year


class TestSearchAuthors:
    """Pins the triage shape and the chain handle: `openalex_id`, never the
    unnormalized `orcid`.
    """

    @staticmethod
    def _author(**over):
        return {
            "id": "https://openalex.org/A1",
            "display_name": "Ada Lovelace",
            "orcid": "https://orcid.org/0000-0002-9322-3515",
            "works_count": 42,
            "cited_by_count": 1701,
            "summary_stats": {"h_index": 19, "i10_index": 25},
            "last_known_institutions": [{"display_name": "MIT", "country_code": "US"}],
            **over,
        }

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "search_authors",
            {"items": [self._author()], "total_results": 91},
        )

        result = await search.search_authors("Ada Lovelace")

        assert result["total_results"] == 91
        assert result["result_count"] == 1
        assert result["results"] == [
            {
                "openalex_id": "https://openalex.org/A1",
                "name": "Ada Lovelace",
                "orcid": "https://orcid.org/0000-0002-9322-3515",
                "last_known_institution": "MIT",
                "works_count": 42,
                "cited_by_count": 1701,
                "h_index": 19,
            }
        ]
        for absent in ("affiliations", "top_topics", "current_institutions", "i10_index"):
            assert absent not in result["results"][0]

    @pytest.mark.asyncio
    async def test_the_orcid_passes_through_verbatim(self, monkeypatch):
        """ORCIDs are not normalized, so only OpenAlex's own spelling resolves."""
        spelling = "http://orcid.org/0000-0002-9322-3515"
        stub_async(
            monkeypatch,
            openalex,
            "search_authors",
            {"items": [self._author(orcid=spelling)], "total_results": 1},
        )

        hit = (await search.search_authors("q"))["results"][0]

        assert hit["orcid"] == spelling

    @pytest.mark.asyncio
    async def test_a_nameless_institution_does_not_mask_a_named_one(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "search_authors",
            {
                "items": [self._author(last_known_institutions=[{}, {"display_name": "Mila"}])],
                "total_results": 1,
            },
        )

        hit = (await search.search_authors("q"))["results"][0]

        assert hit["last_known_institution"] == "Mila"

    @pytest.mark.parametrize(
        "author",
        [
            {"id": "A1"},
            {"id": "A1", "summary_stats": None},
            {"id": "A1", "summary_stats": "not a dict"},
            {"id": "A1", "last_known_institutions": None},
            {"id": "A1", "last_known_institutions": []},
            {"id": "A1", "last_known_institutions": ["not a dict"]},
            {"id": "A1", "last_known_institutions": [{"display_name": None}]},
            {"id": "A1", "last_known_institutions": [{"display_name": ""}]},
        ],
    )
    @pytest.mark.asyncio
    async def test_a_sparse_or_wrong_shaped_hit_degrades_instead_of_raising(
        self, monkeypatch, author
    ):
        """OpenAlex emits explicit nulls rather than dropping a key, so every
        field here is a value the tool must survive rather than raise on."""
        stub_async(monkeypatch, openalex, "search_authors", {"items": [author], "total_results": 1})

        hit = (await search.search_authors("q"))["results"][0]

        assert hit["h_index"] is None
        assert hit["last_known_institution"] is None
        assert set(hit) == {
            "openalex_id",
            "name",
            "orcid",
            "last_known_institution",
            "works_count",
            "cited_by_count",
            "h_index",
        }

    @pytest.mark.asyncio
    async def test_no_matches_is_an_empty_list(self, monkeypatch):
        stub_async(monkeypatch, openalex, "search_authors", {"items": [], "total_results": 0})

        result = await search.search_authors("zzzqqqxxnotanauthor")

        assert result == {"total_results": 0, "result_count": 0, "results": []}


class TestAutocompleteOpenalex:
    """Pins the triage shape and the chain handles: `openalex_id` and `external_id`."""

    @staticmethod
    def _hit(**over):
        return {
            "id": "https://openalex.org/I27837315",
            "display_name": "University of Michigan",
            "hint": "Ann Arbor, USA",
            "entity_type": "institution",
            "external_id": "https://ror.org/00jmfr291",
            "works_count": 993484,
            "cited_by_count": 67912675,
            **over,
        }

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        stub_async(
            monkeypatch, openalex, "autocomplete", {"items": [self._hit()], "total_results": 16534}
        )

        result = await search.autocomplete_openalex("univ of mich", entity_type="institutions")

        assert result["total_results"] == 16534
        assert result["result_count"] == 1
        assert result["results"] == [
            {
                "openalex_id": "https://openalex.org/I27837315",
                "name": "University of Michigan",
                "hint": "Ann Arbor, USA",
                "entity_type": "institution",
                "external_id": "https://ror.org/00jmfr291",
                "works_count": 993484,
                "cited_by_count": 67912675,
            }
        ]

    @pytest.mark.asyncio
    async def test_passes_the_entity_type_through(self, monkeypatch):
        calls = stub_async(monkeypatch, openalex, "autocomplete", {"items": [], "total_results": 0})

        await search.autocomplete_openalex("ada")
        await search.autocomplete_openalex("ada", entity_type="authors")

        assert [kw.get("entity_type") for _, kw in calls] == ["works", "authors"]


class TestSearchOpenAlexFiltersTool:
    @pytest.mark.asyncio
    async def test_forwards_filters_sort_and_page(self, monkeypatch):
        calls = stub_async(monkeypatch, openalex, "search_works", {"total_results": 0, "items": []})

        result = await search.search_openalex(
            query="",
            author_id="A5023888391",
            from_year=2022,
            to_year=2025,
            is_oa=True,
            sort="cited_by_count",
            page=2,
            max_results=5,
        )

        assert result["result_count"] == 0
        assert calls == [
            (
                ("",),
                {
                    "year": None,
                    "from_year": 2022,
                    "to_year": 2025,
                    "author_id": "A5023888391",
                    "is_oa": True,
                    "sort": "cited_by_count",
                    "page": 2,
                    "rows": 5,
                },
            )
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "expected_in_error"),
        [
            pytest.param({"query": "   "}, "author_id", id="empty_query_without_author"),
            pytest.param(
                {"query": "llm", "from_year": 2025, "to_year": 2020},
                "from_year",
                id="inverted_year_range",
            ),
        ],
    )
    async def test_rejects_invalid_filter_combinations(self, kwargs, expected_in_error):
        result = await search.search_openalex(**kwargs)
        assert result["retryable"] is False
        assert expected_in_error in result["error"]


class TestSearchCachedPapersUnindexable:
    """Tool-level reporting of unindexable documents in ``search_cached_papers``."""

    @pytest.fixture
    def markdown_corpus(self):
        _seed_markdown("manual", "english", "# A\n\nTransformer attention.\n")
        _seed_markdown("manual", "punctuation", "# ---\n\n... !!! ??? ***\n")
        _seed_markdown("manual", "emoji", "# \U0001f642\n\n\U0001f600 \U0001f389\n")

    @pytest.mark.asyncio
    async def test_tool_surfaces_the_gap_and_chains_to_find_in_paper(self, markdown_corpus):
        result = await search.search_cached_papers("transformer")

        assert result["unindexable_count"] == 2
        assert {r["stem"] for r in result["unindexable"]} == {"punctuation", "emoji"}
        assert "find_in_paper" in result["unindexable_note"]
        entry = result["unindexable"][0]
        assert entry["canonical_id"] in {"punctuation", "emoji"}
        assert "error" not in await search.find_in_paper(entry["canonical_id"], "x")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("unindexable_override", "expected_in", "expected_not_in"),
        [
            pytest.param(
                None,
                ("no letters or digits",),
                ("ASCII", "non-Latin"),
                id="no_indexable_tokens",
            ),
            pytest.param(
                [{"namespace": "manual", "stem": "x", "reason": "unreadable"}],
                ("could not be read", "import_paper"),
                (),
                id="unreadable",
            ),
            pytest.param(
                [
                    {
                        "namespace": "manual",
                        "stem": "a",
                        "canonical_id": "a",
                        "reason": "unreadable",
                    },
                    {
                        "namespace": "manual",
                        "stem": "b",
                        "canonical_id": "b",
                        "reason": "no_indexable_tokens",
                    },
                ],
                ("no letters or digits", "could not be read", "; "),
                (),
                id="both_reasons",
            ),
        ],
    )
    async def test_unindexable_note_explains_reasons(
        self, markdown_corpus, monkeypatch, unindexable_override, expected_in, expected_not_in
    ):
        if unindexable_override is not None:
            monkeypatch.setattr(corpus, "unindexable", lambda *a, **kw: unindexable_override)

        note = (await search.search_cached_papers("transformer"))["unindexable_note"]

        for needle in expected_in:
            assert needle in note
        for forbidden in expected_not_in:
            assert forbidden not in note

    @pytest.mark.asyncio
    async def test_the_reported_list_is_a_sample_and_the_count_is_not(
        self, markdown_corpus, monkeypatch
    ):
        skipped = [
            {
                "namespace": "manual",
                "stem": f"s{i}",
                "canonical_id": f"s{i}",
                "reason": "no_indexable_tokens",
            }
            for i in range(search._UNINDEXABLE_SAMPLE + 5)
        ]
        monkeypatch.setattr(corpus, "unindexable", lambda *a, **kw: skipped)

        result = await search.search_cached_papers("transformer")

        assert result["unindexable_count"] == len(skipped)
        assert len(result["unindexable"]) == search._UNINDEXABLE_SAMPLE

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stem", "body", "query"),
        [
            pytest.param("english", "# A\n\nTransformer attention.\n", "transformer", id="latin"),
            pytest.param("russian", "# Сети\n\nнейронных сетей.\n", "нейронных", id="non_latin"),
        ],
    )
    async def test_clean_and_non_latin_corpora_report_no_gap(self, stem, body, query):
        _seed_markdown("manual", stem, body)

        result = await search.search_cached_papers(query)

        assert result["result_count"] == 1
        assert "unindexable_count" not in result
        assert "unindexable_note" not in result


_OR_NATIVE = {
    "openreview_id": "sGpCzsfd1K",
    "forum": "sGpCzsfd1K",
    "title": "ChartMimic",
    "authors": ["Cheng Yang", "Chufan Shi"],
    "venue": "ICLR 2025 Poster",
    "venueid": "ICLR.cc/2025/Conference",
    "year": 2025,
    "url": "https://openreview.net/forum?id=sGpCzsfd1K",
    "has_pdf": True,
    "is_dblp": False,
    "bibtex": "@inproceedings{yang2025chartmimic}",
}
_OR_DBLP = {
    "openreview_id": "qFsUkWcQvy",
    "forum": "qFsUkWcQvy",
    "title": "ChartMimic",
    "authors": ["Chufan Shi"],
    "venue": "CoRR 2024",
    "venueid": "dblp.org/journals/CORR/2024",
    "year": 2024,
    "url": "https://openreview.net/forum?id=qFsUkWcQvy",
    "has_pdf": True,
    "is_dblp": True,
    "bibtex": "@article{DBLP:corr/2406.09961}",
}


class TestSearchOpenReview:
    """``search_openreview`` DBLP filtering, BibTeX opt-in, parameter threading, and errors."""

    @pytest.mark.asyncio
    async def test_defaults_exclude_dblp_and_omit_bibtex(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "search_notes",
            {"total_results": 2, "notes": [_OR_DBLP, _OR_NATIVE]},
        )

        result = await search.search_openreview("ChartMimic")

        assert result["total_results"] == 2
        assert result["result_count"] == 1
        assert result["api_version"] == "v2"
        hit = result["results"][0]
        assert hit["openreview_id"] == "sGpCzsfd1K"
        assert hit["first_author"] == "Cheng Yang"
        assert hit["author_count"] == 2
        assert hit["venue"] == "ICLR 2025 Poster"
        assert hit["is_dblp"] is False
        assert "bibtex" not in hit

    @pytest.mark.asyncio
    async def test_include_dblp_and_include_bibtex_flags(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "search_notes",
            {"total_results": 2, "notes": [_OR_DBLP, _OR_NATIVE]},
        )

        result = await search.search_openreview(
            "ChartMimic", include_dblp=True, include_bibtex=True
        )

        assert result["result_count"] == 2
        assert result["results"][0]["is_dblp"] is True
        assert result["results"][0]["bibtex"] == "@article{DBLP:corr/2406.09961}"
        assert result["results"][1]["bibtex"] == "@inproceedings{yang2025chartmimic}"

    @pytest.mark.asyncio
    async def test_threads_field_api_version_page_and_force_refresh(self, monkeypatch):
        captured: dict = {}

        async def _stub(query, **kwargs):
            captured["query"] = query
            captured.update(kwargs)
            return {"total_results": 0, "notes": []}

        monkeypatch.setattr(openreview, "search_notes", _stub)

        result = await search.search_openreview(
            "RevIN",
            field="title",
            api_version="v1",
            max_results=5,
            page=3,
            force_refresh=True,
        )

        assert result["api_version"] == "v1"
        assert captured == {
            "query": "RevIN",
            "field": "title",
            "api_version": "v1",
            "limit": 5,
            "offset": 10,
            "force_refresh": True,
        }

    @pytest.mark.asyncio
    async def test_provider_error_is_enriched_with_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "search_notes",
            {"error": "OpenReview HTTP 429", "retryable": True},
        )

        result = await search.search_openreview("ChartMimic")

        assert result["retryable"] is True
        assert isinstance(result.get("suggestion"), str) and result["suggestion"].strip()
