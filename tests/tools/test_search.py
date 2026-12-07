"""Tests for the search tools in ``tools/search.py``.

Covers the slim hit shape, parameter threading to each provider, the
error contract, and ``find_in_paper``.
"""

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.app import SEARCH_YEAR_MAX, SEARCH_YEAR_MIN
from academic_tools_mcp.providers import arxiv, crossref, openalex
from tests.helpers.conversion_fakes import seed_markdown as _seed_markdown

# ---------------------------------------------------------------------------
# Slim search hits: author_count lets the agent decide whether to paginate
# ---------------------------------------------------------------------------


class TestSearchAuthorCount:
    """Slim search responses dropped the full author list to keep
    payloads small; agents got `first_author` only and had no way to
    know whether the paper has 3 authors or 3,000. ``author_count``
    closes that loop without re-bloating the response.
    """

    @pytest.mark.asyncio
    async def test_search_arxiv_includes_author_count(self, monkeypatch):
        async def fake_search(query, max_results=10, **kwargs):
            return {
                "total_results": 1,
                "entries": [
                    {
                        "id": "http://arxiv.org/abs/2301.00001v1",
                        "title": "Tiny paper",
                        "published": "2023-01-01T00:00:00Z",
                        "authors": [{"name": "Jane Doe"}, {"name": "John Roe"}],
                    },
                ],
            }

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        result = await server.search_arxiv("anything")
        assert result["results"][0]["author_count"] == 2
        assert result["results"][0]["first_author"] == "Jane Doe"

    @pytest.mark.asyncio
    async def test_search_arxiv_zero_authors(self, monkeypatch):
        # Defensive: the parser returns [] for missing authors. The slim
        # tool must still report 0, not crash, and not omit the field.
        async def fake_search(query, max_results=10, **kwargs):
            return {
                "total_results": 1,
                "entries": [
                    {
                        "id": "http://arxiv.org/abs/2301.99999",
                        "title": "Authorless oddity",
                        "published": "2023-01-01T00:00:00Z",
                        "authors": [],
                    }
                ],
            }

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        result = await server.search_arxiv("anything")
        assert result["results"][0]["author_count"] == 0
        assert result["results"][0]["first_author"] is None

    @pytest.mark.asyncio
    async def test_search_arxiv_response_shape_matches_crossref(self, monkeypatch):
        # search_arxiv and search_crossref_by_title must return the same
        # top-level shape so an agent can branch on the source without
        # feature-detecting field names. total_results is the upstream
        # match count (how many exist); result_count is how many hits the
        # call actually returned.
        async def fake_arxiv(query, max_results=10, **kwargs):
            return {"total_results": 0, "entries": []}

        async def fake_crossref(bibliographic, year=None, rows=5):
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(arxiv, "search_papers", fake_arxiv)
        monkeypatch.setattr(crossref, "search_works", fake_crossref)

        arxiv_result = await server.search_arxiv("anything")
        crossref_result = await server.search_crossref_by_title("anything")
        assert set(arxiv_result.keys()) == {"total_results", "result_count", "results"}
        assert set(crossref_result.keys()) == set(arxiv_result.keys())

    @pytest.mark.asyncio
    async def test_search_arxiv_total_vs_result_count(self, monkeypatch):
        # total_results is arXiv's upstream match count; result_count is
        # how many hits this page returned. They are NOT the same number.
        async def fake_search(query, max_results=10, **kwargs):
            return {
                "total_results": 50000,
                "entries": [
                    {
                        "id": "http://arxiv.org/abs/2301.00001v1",
                        "title": "One of many",
                        "published": "2023-01-01T00:00:00Z",
                        "authors": [{"name": "Jane Doe"}],
                    },
                ],
            }

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        result = await server.search_arxiv("anything")
        assert result["total_results"] == 50000
        assert result["result_count"] == 1

    @pytest.mark.asyncio
    async def test_search_crossref_total_vs_result_count(self, monkeypatch):
        # Crossref exposes message.total-results upstream; the tool surfaces
        # it as total_results (NOT len of the returned page) plus a
        # result_count for the page size, matching search_arxiv.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["One of many"],
                        "author": [{"given": "Jane", "family": "Doe"}],
                        "published-online": {"date-parts": [[2023]]},
                    }
                ],
                "total_results": 312,
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["total_results"] == 312
        assert result["result_count"] == 1

    @pytest.mark.asyncio
    async def test_search_crossref_date_parts_none(self, monkeypatch):
        # Malformed Crossref record: date-parts present but null. Must not
        # crash (TypeError on None[0]) — degrade to year=None.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["Null date-parts"],
                        "published-online": {"date-parts": None},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["year"] is None

    @pytest.mark.asyncio
    async def test_search_crossref_date_parts_empty(self, monkeypatch):
        # Malformed Crossref record: date-parts is an empty list. Must not
        # crash (IndexError on [][0]) — degrade to year=None.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["Empty date-parts"],
                        "published-print": {"date-parts": []},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["year"] is None

    @pytest.mark.asyncio
    async def test_search_crossref_year_from_posted(self, monkeypatch):
        # bioRxiv/preprint records carry their date under `posted`, not
        # published-print/-online. The de-facto bioRxiv search must still
        # surface the year.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1101/2024.05.01.123",
                        "title": ["A preprint"],
                        "author": [{"given": "Jane", "family": "Doe"}],
                        "posted": {"date-parts": [[2024, 5]]},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["year"] == 2024

    @pytest.mark.asyncio
    async def test_search_crossref_org_first_author(self, monkeypatch):
        # Consortium authors carry a `name` field with no given/family.
        # first_author must surface it instead of dropping to None.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["Big collaboration paper"],
                        "author": [{"name": "The ATLAS Collaboration"}],
                        "published-online": {"date-parts": [[2023]]},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["first_author"] == "The ATLAS Collaboration"
        assert result["results"][0]["author_count"] == 1

    @pytest.mark.asyncio
    async def test_search_crossref_by_title_includes_author_count(self, monkeypatch):
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["Some title"],
                        "author": [
                            {"given": "Jane", "family": "Doe"},
                            {"given": "John", "family": "Roe"},
                            {"given": "Alice", "family": "Smith"},
                        ],
                        "published-online": {"date-parts": [[2023]]},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["author_count"] == 3
        assert result["results"][0]["first_author"] == "Jane Doe"

    @pytest.mark.asyncio
    async def test_search_crossref_missing_author_field(self, monkeypatch):
        # Some Crossref records omit the author array entirely. The
        # slim tool must report 0 instead of NoneType / KeyError.
        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["No-author edge case"],
                        "published-online": {"date-parts": [[2023]]},
                    }
                ],
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert result["results"][0]["author_count"] == 0
        assert result["results"][0]["first_author"] is None


class TestSearchParameterThreading:
    """Every search parameter has to reach the provider. Six of them were
    accepted at the MCP boundary and asserted nowhere, so a mis-wired keyword
    would have shipped green.
    """

    @pytest.mark.asyncio
    async def test_search_arxiv_threads_max_results_at_both_bounds(self, monkeypatch):
        seen = []

        async def fake_search(query, max_results=10, **kwargs):
            seen.append(max_results)
            return {"total_results": 0, "entries": []}

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        await server.search_arxiv("x", max_results=1)
        await server.search_arxiv("x", max_results=arxiv.MAX_SEARCH_RESULTS)
        assert seen == [1, arxiv.MAX_SEARCH_RESULTS]

    @pytest.mark.asyncio
    async def test_search_arxiv_threads_page_and_sort(self, monkeypatch):
        seen = {}

        async def fake_search(query, max_results=10, **kwargs):
            seen.update(max_results=max_results, **kwargs)
            return {"total_results": 0, "entries": []}

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        await server.search_arxiv(
            "x", max_results=10, page=3, sort_by="submitted", sort_order="ascending"
        )
        assert seen == {
            "max_results": 10,
            "start": 20,
            "sort_by": "submitted",
            "sort_order": "ascending",
        }

    @pytest.mark.asyncio
    async def test_search_arxiv_defaults_to_the_first_page_by_relevance(self, monkeypatch):
        seen = {}

        async def fake_search(query, max_results=10, **kwargs):
            seen.update(kwargs)
            return {"total_results": 0, "entries": []}

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        await server.search_arxiv("x")
        assert seen == {"start": 0, "sort_by": "relevance", "sort_order": "descending"}

    @pytest.mark.asyncio
    async def test_search_crossref_threads_year_and_max_results(self, monkeypatch):
        seen = {}

        async def fake_search(bibliographic, year=None, rows=5):
            seen.update(bibliographic=bibliographic, year=year, rows=rows)
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(crossref, "search_works", fake_search)

        await server.search_crossref_by_title("attention", year=2017, max_results=20)
        assert seen == {"bibliographic": "attention", "year": 2017, "rows": 20}

    @pytest.mark.asyncio
    async def test_the_crossref_bound_is_the_provider_constant(self):
        # The cap belongs to crossref, not to a number transcribed here.
        field = server.search_crossref_by_title.__annotations__["max_results"].__metadata__[0]
        assert field.metadata[1].le == crossref.MAX_SEARCH_ROWS

    @pytest.mark.asyncio
    async def test_search_crossref_defaults_to_five_rows(self, monkeypatch):
        seen = []

        async def fake_search(bibliographic, year=None, rows=5):
            seen.append(rows)
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(crossref, "search_works", fake_search)

        await server.search_crossref_by_title("anything")
        assert seen == [5]


class TestSearchErrorContract:
    """An errored search never leaks a partial result list, and its advice
    must not argue with the retry verdict it rides beside.
    """

    @pytest.mark.asyncio
    async def test_a_page_past_arxivs_window_is_told_to_narrow_not_rewrite(self, monkeypatch):
        """The query is fine; paging further is what cannot work."""
        requests = []

        async def fake_get(url, **kwargs):
            requests.append(kwargs)
            raise AssertionError("a page past the window must not reach arXiv")

        monkeypatch.setattr(arxiv, "_throttled_get", fake_get)

        page = arxiv.MAX_SEARCH_WINDOW // arxiv.MAX_SEARCH_RESULTS + 1
        result = await server.search_arxiv("x", max_results=arxiv.MAX_SEARCH_RESULTS, page=page)

        assert result["retryable"] is False
        assert result["beyond_window"] is True
        assert "Narrow the query" in result["suggestion"]
        assert requests == []

    @pytest.mark.asyncio
    async def test_a_rejected_arxiv_query_is_told_to_rewrite_not_retry(self, monkeypatch):
        # arXiv answers a malformed query with a 400 + an api/errors entry, which
        # the provider classifies `retryable: False`. Advising a retry sends the
        # agent back at a call that cannot succeed.
        async def fake_search(query, max_results=10, **kwargs):
            return {"error": "arXiv rejected the search query: ti:", "retryable": False}

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        result = await server.search_arxiv("ti:")
        assert "Rewrite the query" in result["suggestion"]
        assert "temporarily unavailable" not in result["suggestion"]
        assert "results" not in result and "result_count" not in result

    @pytest.mark.asyncio
    async def test_a_transient_arxiv_failure_is_told_to_retry(self, monkeypatch):
        async def fake_search(query, max_results=10, **kwargs):
            return {"error": "arXiv request timed out", "retryable": True}

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        result = await server.search_arxiv("anything")
        assert "temporarily unavailable" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_crossref_error_points_at_the_preprint_search(self, monkeypatch):
        async def fake_search(bibliographic, year=None, rows=5):
            return {"error": "Crossref unavailable", "retryable": True}

        monkeypatch.setattr(crossref, "search_works", fake_search)

        result = await server.search_crossref_by_title("anything")
        assert "search_arxiv" in result["suggestion"]
        assert "results" not in result and "result_count" not in result


class TestSearchHitFields:
    """The triage hit's chainable handles and its year."""

    @pytest.mark.asyncio
    async def test_the_hit_carries_the_bare_arxiv_id(self, monkeypatch):
        # `arxiv_id` is what the docstring's "free cache hit" promise rests on;
        # it must be the bare versioned id, not the Atom URL.
        async def fake_search(query, max_results=10, **kwargs):
            return {
                "total_results": 1,
                "entries": [
                    {
                        "id": "http://arxiv.org/abs/2301.00001v1",
                        "title": "T",
                        "published": "2023-04-05T00:00:00Z",
                        "authors": [{"name": "Jane Doe"}],
                    }
                ],
            }

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        hit = (await server.search_arxiv("anything"))["results"][0]
        assert hit["arxiv_id"] == "2301.00001v1"
        assert hit["published_year"] == 2023

    @pytest.mark.asyncio
    async def test_a_superscript_year_degrades_instead_of_raising(self, monkeypatch):
        """`"²⁰²³".isdigit()` is True and `int()` on it raises ValueError.

        `arxiv.search_papers` documents avoiding the same trap when parsing
        `totalResults`; the year parse must agree with it.
        """

        async def fake_search(query, max_results=10, **kwargs):
            return {
                "total_results": 1,
                "entries": [
                    {
                        "id": "http://arxiv.org/abs/2301.1",
                        "title": "T",
                        "published": "\u00b2\u2070\u00b2\u00b3-01-01",
                        "authors": [],
                    }
                ],
            }

        monkeypatch.setattr(arxiv, "search_papers", fake_search)

        hit = (await server.search_arxiv("anything"))["results"][0]
        assert hit["published_year"] is None

    @pytest.mark.asyncio
    async def test_a_non_dict_crossref_author_row_is_filtered_not_fatal(self, monkeypatch):
        """`search_works` types the items but not their `author` rows.

        A bare-string row used to reach `.get()` as an AttributeError, and the
        wrong-shape body is positive-cached for the full TTL — so every call
        raised until the entry expired.
        """

        async def fake_search(bibliographic, year=None, rows=5):
            return {
                "items": [
                    {
                        "DOI": "10.1234/x",
                        "title": ["Mixed rows"],
                        "author": ["Jane Doe", {"given": "John", "family": "Roe"}],
                    }
                ],
                "total_results": 1,
            }

        monkeypatch.setattr(crossref, "search_works", fake_search)

        hit = (await server.search_crossref_by_title("anything"))["results"][0]
        # Counted the same list the name came from: one usable row, not two.
        assert hit["first_author"] == "John Roe"
        assert hit["author_count"] == 1

    @pytest.mark.asyncio
    async def test_an_absent_upstream_total_is_zero_on_both_tools(self, monkeypatch):
        # Crossref omits `total-results` on some responses. The key means the
        # same thing on both tools or an agent cannot branch on it.
        async def fake_arxiv(query, max_results=10, **kwargs):
            return {"entries": []}

        async def fake_crossref(bibliographic, year=None, rows=5):
            return {"items": []}

        monkeypatch.setattr(arxiv, "search_papers", fake_arxiv)
        monkeypatch.setattr(crossref, "search_works", fake_crossref)

        assert (await server.search_arxiv("x"))["total_results"] == 0
        assert (await server.search_crossref_by_title("x"))["total_results"] == 0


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
        result = await server.find_in_paper("2301.00001", "anything")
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

        result = await server.find_in_paper("2301.00001", "variational dropout")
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

        loose = await server.find_in_paper("2301.00002", "set")
        assert loose["result_count"] == 3  # subset, Set, sets

        whole = await server.find_in_paper("2301.00002", "set", whole_words=True)
        assert [h["match"] for h in whole["results"]] == ["Set"]

        cased = await server.find_in_paper("2301.00002", "Set", case_sensitive=True)
        assert [h["match"] for h in cased["results"]] == ["Set"]

    @pytest.mark.asyncio
    async def test_the_echoed_identifier_is_canonical(self):
        """One markdown file must not answer to two identities.

        Every other tool that echoes an identifier canonicalizes it first —
        `_canonical_id` on the paper family, `doi` on the graph tools.
        """
        _seed_markdown("arxiv", "2301.00003v2", "# T\n\n## Intro\n\ndropout.\n")

        for spelling in ("2301.00003v2", "arXiv:2301.00003v2"):
            result = await server.find_in_paper(spelling, "dropout")
            assert result["paper_identifier"] == "2301.00003v2"

    @pytest.mark.asyncio
    async def test_truncated_is_true_when_more_matches_exist(self):
        _seed_markdown("arxiv", "2301.00004", "# T\n\n## Intro\n\ndropout dropout dropout.\n")

        capped = await server.find_in_paper("2301.00004", "dropout", max_results=2)
        assert capped["result_count"] == 2
        assert capped["truncated"] is True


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

    def _stub(self, monkeypatch, response):
        async def fake_search(query, **kwargs):
            return response

        monkeypatch.setattr(openalex, "search_works", fake_search)

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        self._stub(monkeypatch, {"items": [self._work()], "total_results": 4242})

        result = await server.search_openalex("attention")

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

    @pytest.mark.parametrize(
        ("over", "expected_pmid", "expected_arxiv_id"),
        [
            (
                {
                    "ids": {
                        "pmid": "https://pubmed.ncbi.nlm.nih.gov/31452104",
                        "arxiv": "https://arxiv.org/abs/1706.03762v5",
                    }
                },
                "31452104",
                "1706.03762",
            ),
            (
                {
                    "locations": [
                        {
                            "landing_page_url": "https://arxiv.org/abs/2301.00001v2",
                            "pdf_url": "https://arxiv.org/pdf/2301.00001v2.pdf",
                        }
                    ]
                },
                None,
                "2301.00001",
            ),
            (
                {"ids": {"arxiv": "https://arxiv.org/abs/math.GT/0309136v1"}},
                None,
                "math.GT/0309136",
            ),
            (
                {"ids": {"pmid": "not-a-pmid", "arxiv": "https://example.com/not-arxiv"}},
                None,
                None,
            ),
            (
                {"ids": {"pmid": 12345, "arxiv": 12345}, "locations": ["not-a-dict"]},
                None,
                None,
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_surfaces_bare_pmid_and_versionless_arxiv_id(
        self, monkeypatch, over, expected_pmid, expected_arxiv_id
    ):
        self._stub(monkeypatch, {"items": [self._work(**over)], "total_results": 1})

        hit = (await server.search_openalex("q"))["results"][0]

        assert hit["pmid"] == expected_pmid
        assert hit["arxiv_id"] == expected_arxiv_id

    @pytest.mark.asyncio
    async def test_doi_is_bare_so_it_chains_straight_back_in(self, monkeypatch):
        """OpenAlex returns a resolver URL; handing that on makes the agent
        normalize it before every follow-up call."""
        self._stub(monkeypatch, {"items": [self._work()], "total_results": 1})

        result = await server.search_openalex("q")

        assert result["results"][0]["doi"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_a_work_without_a_doi_still_carries_its_openalex_id(self, monkeypatch):
        self._stub(monkeypatch, {"items": [self._work(doi=None)], "total_results": 1})

        hit = (await server.search_openalex("q"))["results"][0]

        assert hit["doi"] is None
        assert hit["openalex_id"] == "https://openalex.org/W1"

    @pytest.mark.asyncio
    async def test_the_author_list_is_omitted_but_counted(self, monkeypatch):
        """A consortium paper would otherwise balloon the triage response."""
        many = [{"author": {"display_name": f"A{i}"}} for i in range(3000)]
        self._stub(monkeypatch, {"items": [self._work(authorships=many)], "total_results": 1})

        hit = (await server.search_openalex("q"))["results"][0]

        assert hit["author_count"] == 3000
        assert "authors" not in hit

    @pytest.mark.parametrize(
        ("work", "author_count"),
        [
            ({"id": "W1"}, 0),
            ({"id": "W1", "authorships": None}, 0),
            # A non-dict entry is not an authorship, so it is not counted.
            ({"id": "W1", "authorships": ["not a dict"]}, 0),
            # A real authorship with a null author *is* one: the count follows
            # the filtered list the name was picked from.
            ({"id": "W1", "authorships": [{"author": None}]}, 1),
            ({"id": "W1", "doi": 42, "open_access": "not a dict"}, 0),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_sparse_or_wrong_shaped_hit_degrades_instead_of_raising(
        self, monkeypatch, work, author_count
    ):
        """OpenAlex nulls are load-bearing: it emits `"authorships": null` rather
        than dropping the key, so no `.get(k, default)` alone is trusted."""
        self._stub(monkeypatch, {"items": [work], "total_results": 1})

        hit = (await server.search_openalex("q"))["results"][0]

        assert hit["doi"] is None
        assert hit["first_author"] is None
        assert hit["author_count"] == author_count
        assert hit["is_oa"] is None

    @pytest.mark.asyncio
    async def test_total_results_is_an_int_when_openalex_omits_its_count(self, monkeypatch):
        """The key means the same thing on every search tool, so an agent can
        branch on it without feature-detecting per tool."""
        self._stub(monkeypatch, {"items": [], "total_results": None})

        result = await server.search_openalex("q")

        assert result["total_results"] == 0
        assert result["result_count"] == 0

    @pytest.mark.asyncio
    async def test_an_error_gains_a_suggestion(self, monkeypatch):
        self._stub(monkeypatch, {"error": "OpenAlex unavailable", "retryable": True})

        result = await server.search_openalex("q")

        assert result["retryable"] is True
        assert "suggestion" in result

    @pytest.mark.asyncio
    async def test_query_year_and_cap_reach_the_provider(self, monkeypatch):
        seen = {}

        async def fake_search(query, **kwargs):
            seen.update(query=query, **kwargs)
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(openalex, "search_works", fake_search)

        await server.search_openalex("deep learning", year=2020, max_results=25)

        assert seen["query"] == "deep learning"
        assert seen["year"] == 2020
        assert seen["rows"] == 25


class TestSearchYearBounds:
    """Both search tools declare a generous publication-year range.

    `ge`/`le` are enforced at the MCP boundary, not in Python, so this
    constrains the test domain to the edges rather than asserting a rejection
    an in-process caller never sees.
    The bound exists to turn a pasted identifier or a negative into a schema
    error instead of an upstream 400.
    """

    @pytest.mark.parametrize("tool", ["search_crossref_by_title", "search_openalex"])
    @pytest.mark.parametrize("year", [SEARCH_YEAR_MIN, 1665, 2026, SEARCH_YEAR_MAX])
    @pytest.mark.asyncio
    async def test_the_whole_declared_range_reaches_the_provider(self, monkeypatch, tool, year):
        """1665 is the Philosophical Transactions' first volume — both indexes carry it."""
        seen = {}

        async def fake(query, *, year=None, rows=10, **_extra):
            seen["year"] = year
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(crossref, "search_works", fake)
        monkeypatch.setattr(openalex, "search_works", fake)

        await getattr(server, tool)("anything", year=year)
        assert seen["year"] == year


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

    def _stub(self, monkeypatch, response):
        async def fake_search(query, **kwargs):
            return response

        monkeypatch.setattr(openalex, "search_authors", fake_search)

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        self._stub(monkeypatch, {"items": [self._author()], "total_results": 91})

        result = await server.search_authors("Ada Lovelace")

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

    @pytest.mark.asyncio
    async def test_the_hit_is_slimmer_than_get_author_on_purpose(self, monkeypatch):
        """Keeping get_author's fields out is what keeps the two independent."""
        self._stub(monkeypatch, {"items": [self._author()], "total_results": 1})

        hit = (await server.search_authors("q"))["results"][0]

        for absent in ("affiliations", "top_topics", "current_institutions", "i10_index"):
            assert absent not in hit

    @pytest.mark.asyncio
    async def test_the_orcid_passes_through_verbatim(self, monkeypatch):
        """ORCIDs are not normalized, so only OpenAlex's own spelling resolves."""
        spelling = "http://orcid.org/0000-0002-9322-3515"
        self._stub(monkeypatch, {"items": [self._author(orcid=spelling)], "total_results": 1})

        hit = (await server.search_authors("q"))["results"][0]

        assert hit["orcid"] == spelling

    @pytest.mark.asyncio
    async def test_a_nameless_institution_does_not_mask_a_named_one(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "items": [self._author(last_known_institutions=[{}, {"display_name": "Mila"}])],
                "total_results": 1,
            },
        )

        hit = (await server.search_authors("q"))["results"][0]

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
        self._stub(monkeypatch, {"items": [author], "total_results": 1})

        hit = (await server.search_authors("q"))["results"][0]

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
        self._stub(monkeypatch, {"items": [], "total_results": 0})

        result = await server.search_authors("zzzqqqxxnotanauthor")

        assert result == {"total_results": 0, "result_count": 0, "results": []}

    @pytest.mark.asyncio
    async def test_a_missing_upstream_total_still_reports_an_int(self, monkeypatch):
        """One meaning across the family, or agents cannot branch on it."""
        self._stub(monkeypatch, {"items": [self._author()], "total_results": None})

        result = await server.search_authors("q")

        assert result["total_results"] == 0

    @pytest.mark.asyncio
    async def test_an_error_is_enriched_and_keeps_the_provider_verdict(self, monkeypatch):
        self._stub(monkeypatch, {"error": "OpenAlex is unavailable", "retryable": True})

        result = await server.search_authors("q")

        assert result["retryable"] is True
        assert "suggestion" in result
        assert "results" not in result
        assert "result_count" not in result

    @pytest.mark.asyncio
    async def test_threads_the_query_and_the_row_count(self, monkeypatch):
        seen = {}

        async def fake_search(query, *, rows=10):
            seen.update(query=query, rows=rows)
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(openalex, "search_authors", fake_search)

        await server.search_authors("Ada Lovelace", max_results=25)

        assert seen == {"query": "Ada Lovelace", "rows": 25}

    @pytest.mark.asyncio
    async def test_defaults_to_ten_rows(self, monkeypatch):
        seen = []

        async def fake_search(query, *, rows=10):
            seen.append(rows)
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(openalex, "search_authors", fake_search)

        await server.search_authors("q")

        assert seen == [10]

    @pytest.mark.asyncio
    async def test_the_bound_is_the_provider_constant(self):
        # The cap belongs to openalex, not to a number transcribed here.
        field = server.search_authors.__annotations__["max_results"].__metadata__[0]
        assert field.metadata[1].le == openalex.MAX_SEARCH_RESULTS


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

    def _stub(self, monkeypatch, response):
        async def fake_autocomplete(query, **kwargs):
            return response

        monkeypatch.setattr(openalex, "autocomplete", fake_autocomplete)

    @pytest.mark.asyncio
    async def test_returns_the_slim_triage_shape(self, monkeypatch):
        self._stub(monkeypatch, {"items": [self._hit()], "total_results": 16534})

        result = await server.autocomplete_openalex("univ of mich", entity_type="institutions")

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
        seen: list[str] = []

        async def fake_autocomplete(query, **kwargs):
            seen.append(kwargs.get("entity_type"))
            return {"items": [], "total_results": 0}

        monkeypatch.setattr(openalex, "autocomplete", fake_autocomplete)

        await server.autocomplete_openalex("ada")
        await server.autocomplete_openalex("ada", entity_type="authors")

        assert seen == ["works", "authors"]

    @pytest.mark.asyncio
    async def test_a_missing_total_still_reports_an_int(self, monkeypatch):
        """Every search tool owes a `more exist` signal, and agents branch on the type."""
        self._stub(monkeypatch, {"items": [], "total_results": None})

        result = await server.autocomplete_openalex("nothing at all")

        assert result["total_results"] == 0
        assert result["result_count"] == 0

    @pytest.mark.asyncio
    async def test_an_error_carries_a_suggestion(self, monkeypatch):
        self._stub(monkeypatch, {"error": "OpenAlex timed out.", "retryable": True})

        result = await server.autocomplete_openalex("univ")

        assert result["retryable"] is True
        assert "suggestion" in result


class TestSearchOpenAlexFiltersTool:
    @pytest.mark.asyncio
    async def test_forwards_filters_sort_and_page(self, monkeypatch):
        captured: dict = {}

        async def fake_search(query="", **kwargs):
            captured["query"] = query
            captured.update(kwargs)
            return {"total_results": 0, "items": []}

        monkeypatch.setattr(openalex, "search_works", fake_search)

        result = await server.search_openalex(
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
        assert captured == {
            "query": "",
            "year": None,
            "from_year": 2022,
            "to_year": 2025,
            "author_id": "A5023888391",
            "is_oa": True,
            "sort": "cited_by_count",
            "page": 2,
            "rows": 5,
        }

    @pytest.mark.asyncio
    async def test_rejects_empty_query_without_author_id(self):
        result = await server.search_openalex(query="   ")
        assert result["retryable"] is False
        assert "author_id" in result["error"]

    @pytest.mark.asyncio
    async def test_rejects_inverted_year_range(self):
        result = await server.search_openalex(query="llm", from_year=2025, to_year=2020)
        assert result["retryable"] is False
        assert "from_year" in result["error"]
