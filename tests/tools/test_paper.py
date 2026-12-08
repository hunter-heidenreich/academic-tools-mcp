"""Tests for the core unified single-paper tools in ``tools/paper.py``.

Covers provider dispatch, canonical ID echoing, centralized error hints,
author shape symmetry and pagination, abstract/BibTeX dispatch,
``force_refresh`` threading, unknown-identifier refusal, ``cited_by_count``
propagation, and untyped nested-field guards.
"""

from typing import ClassVar

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import acl, arxiv, biorxiv, openalex
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import (
    make_arxiv_paper,
    make_biorxiv_paper,
    make_openalex_work,
    stub_async,
)


class TestAuthorsShapeSymmetry:
    """Agents that paginate get_paper_authors expect the same keys
    regardless of which provider serves the paper. Earlier the
    page_institutions / page_institution_count fields only appeared on
    the OpenAlex branch, which forced agent code to feature-detect the
    shape mid-loop. They now appear on every branch (empty for arxiv /
    biorxiv where the upstream API doesn't carry institution rollups).
    """

    @pytest.mark.asyncio
    async def test_arxiv_branch_includes_empty_institution_fields(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(authors=[{"name": "Jane Doe"}, {"name": "John Roe"}]),
        )

        result = await server.get_paper_authors("2301.00001")
        assert result["_source"] == "arxiv"
        assert result["page_institutions"] == []
        assert result["page_institution_count"] == 0

    @pytest.mark.asyncio
    async def test_biorxiv_branch_includes_empty_institution_fields(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                doi="10.1101/x",
                author_corresponding="Jane Doe",
                author_corresponding_institution="Some Lab",
            ),
        )

        result = await server.get_paper_authors("10.1101/x")
        assert result["_source"] == "biorxiv"
        assert result["page_institutions"] == []
        assert result["page_institution_count"] == 0
        # Author-corresponding fields still surface independently.
        assert result["author_corresponding"] == "Jane Doe"
        assert result["author_corresponding_institution"] == "Some Lab"

    @pytest.mark.asyncio
    async def test_openalex_branch_populates_institutions(self, monkeypatch):
        # Sanity check that the OpenAlex branch still rolls up
        # institutions from the page — symmetry can't come at the cost
        # of the original behaviour.
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                authorships=[
                    {
                        "author": {"id": "A1", "display_name": "Jane Doe"},
                        "institutions": [{"display_name": "MIT"}],
                    },
                    {
                        "author": {"id": "A2", "display_name": "John Roe"},
                        "institutions": [{"display_name": "MIT"}, {"display_name": "Stanford"}],
                    },
                ]
            ),
        )

        result = await server.get_paper_authors("10.1234/x")
        assert result["_source"] == "openalex"
        # MIT appears in both authorships; dedupe keeps it once.
        assert sorted(result["page_institutions"]) == ["MIT", "Stanford"]
        assert result["page_institution_count"] == 2


class TestCanonicalIdInResponses:
    """Every successful metadata response carries _canonical_id (the
    provider's normalized form of the input identifier). Agents reuse
    that across subsequent tool calls instead of re-normalizing whatever
    the user originally typed.
    """

    @pytest.mark.asyncio
    async def test_arxiv_metadata_keeps_version_and_lowercases(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(id="http://arxiv.org/abs/2301.00001v3", title="x"),
        )

        # Caller passes the version-suffixed form; canonical keeps it, so a
        # request for v3 can never be answered from another version's entry.
        result = await server.get_paper_metadata("2301.00001v3")
        assert result["_canonical_id"] == "2301.00001v3"

    @pytest.mark.asyncio
    async def test_openalex_metadata_lowercases_doi(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(title="x", doi="https://doi.org/10.1038/X.2024.Y"),
        )

        # Mixed-case URL form normalises to lowercase bare DOI.
        result = await server.get_paper_metadata("https://doi.org/10.1038/X.2024.Y")
        assert result["_canonical_id"] == "10.1038/x.2024.y"

    @pytest.mark.asyncio
    async def test_canonical_id_present_across_paper_tool_family(self, monkeypatch):
        # All four unified paper tools must echo _canonical_id so an
        # agent that branches on _source always finds the same field.
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(title="x", summary="a"),
        )

        for tool in (
            server.get_paper_metadata,
            server.get_paper_authors,
            server.get_paper_abstract,
            server.get_paper_bibtex,
        ):
            result = await tool("2301.00001v1")
            assert result["_canonical_id"] == "2301.00001v1", (
                f"{tool.__name__} missing canonical id"
            )

    @pytest.mark.asyncio
    async def test_follow_published_canonical_is_journal_doi(self, monkeypatch):
        # When follow_published chains from a bioRxiv preprint to the
        # OpenAlex journal record, _canonical_id must reflect the
        # journal DOI (the paper the response now describes), with the
        # original preprint DOI surfaced separately as preprint_doi.
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                title="Preprint",
                published_doi="10.1038/S41586-024-07000-0",
            ),
        )
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            lambda doi, **kw: make_openalex_work(title="Journal version", doi=doi),
        )

        result = await server.get_paper_metadata("10.1101/2024.01.01.123", follow_published=True)
        assert result["_source"] == "openalex_via_biorxiv"
        assert result["_canonical_id"] == "10.1038/s41586-024-07000-0"
        assert result["preprint_doi"] == "10.1101/2024.01.01.123"


class TestFetchSourceDispatch:
    """_fetch_source resolves identifier → (source, canonical_id, raw_obj),
    returning the raw (un-enriched) provider object so get_paper_metadata can
    inspect provider-specific error flags before a suggestion is attached."""

    @pytest.mark.asyncio
    async def test_arxiv_success_returns_canonical_and_raw(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(title="T"))
        source, cid, obj = await paper._fetch_source("2301.00001v1")
        assert source == "arxiv"
        assert cid == "2301.00001v1"
        assert obj["title"] == "T"

    @pytest.mark.asyncio
    async def test_error_is_left_unenriched(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_work", {"error": "boom"})
        source, _, obj = await paper._fetch_source("10.1234/x")
        assert source == "openalex"
        assert obj == {"error": "boom"}  # no suggestion attached by _fetch_source

    @pytest.mark.asyncio
    async def test_unknown_identifier_yields_source_none(self):
        source, cid, obj = await paper._fetch_source("not-an-identifier-at-all")
        assert source is None
        assert cid is None
        assert "error" in obj


class TestMetadataHintsCentralized:
    """All four unified paper tools surface the same per-source error
    suggestion. The text lives once in the _*_METADATA_HINT constants;
    every tool must route through them rather than re-inlining the
    literal, so a future edit to a constant propagates everywhere.
    """

    @pytest.mark.asyncio
    async def test_sibling_tools_emit_the_canonical_hint(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "get_paper", {"error": "boom"})
        stub_async(monkeypatch, biorxiv, "get_paper", {"error": "boom"})
        stub_async(monkeypatch, acl, "get_paper", {"error": "boom"})
        stub_async(monkeypatch, openalex, "get_work", {"error": "boom"})

        cases = [
            ("2301.00001", paper._METADATA_HINT_BY_SOURCE["arxiv"]),
            ("10.1101/2024.01.01.123", paper._METADATA_HINT_BY_SOURCE["biorxiv"]),
            ("P16-1160", paper._METADATA_HINT_BY_SOURCE["acl_anthology"]),
            ("10.1038/s41586-024-07000-0", paper._METADATA_HINT_BY_SOURCE["openalex"]),
        ]
        sibling_tools = (
            server.get_paper_authors,
            server.get_paper_abstract,
            server.get_paper_bibtex,
        )
        for tool in sibling_tools:
            for identifier, expected_hint in cases:
                result = await tool(identifier)
                assert result["suggestion"] == expected_hint, (
                    f"{tool.__name__}({identifier!r}) must use the shared hint constant"
                )


def _flat_authors(n):
    return [{"name": f"A{i}"} for i in range(n)]


class TestAuthorsPagination:
    """`page_bounds` is shared with the graph tools, but the envelope around it
    is this tool's own — and no example had ever passed `page` or `page_size`.
    """

    @pytest.mark.asyncio
    async def test_pages_are_disjoint_and_cover_the_list(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(authors=_flat_authors(5)))

        first = await server.get_paper_authors("2301.00001", page=1, page_size=2)
        second = await server.get_paper_authors("2301.00001", page=2, page_size=2)
        third = await server.get_paper_authors("2301.00001", page=3, page_size=2)

        assert [a["name"] for a in first["authors"]] == ["A0", "A1"]
        assert [a["name"] for a in second["authors"]] == ["A2", "A3"]
        assert [a["name"] for a in third["authors"]] == ["A4"]
        assert first["has_more"] is True
        assert second["has_more"] is True
        assert third["has_more"] is False
        assert first["author_count"] == second["author_count"] == 5

    @pytest.mark.asyncio
    async def test_a_page_past_the_end_is_empty(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(authors=_flat_authors(3)))

        result = await server.get_paper_authors("2301.00001", page=9, page_size=25)
        assert result["authors"] == []
        assert result["has_more"] is False
        assert result["author_count"] == 3
        assert result["page"] == 9 and result["page_size"] == 25

    @pytest.mark.asyncio
    async def test_both_page_size_bounds(self, monkeypatch):
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(authors=_flat_authors(30)))

        one = await server.get_paper_authors("2301.00001", page=1, page_size=1)
        cap = await server.get_paper_authors("2301.00001", page=1, page_size=25)
        assert len(one["authors"]) == 1
        assert len(cap["authors"]) == 25
        assert cap["has_more"] is True

    @pytest.mark.asyncio
    async def test_biorxiv_corresponding_fields_appear_on_every_page(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                doi="10.1101/x",
                authors=_flat_authors(3),
                author_corresponding="Jane Doe",
                author_corresponding_institution="Some Lab",
            ),
        )

        second = await server.get_paper_authors("10.1101/x", page=2, page_size=2)
        assert [a["name"] for a in second["authors"]] == ["A2"]
        assert second["author_corresponding"] == "Jane Doe"
        assert second["author_corresponding_institution"] == "Some Lab"

    @pytest.mark.asyncio
    async def test_the_institution_rollup_is_per_page_not_global(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                authorships=[
                    {
                        "author": {"id": "A1", "display_name": "Jane"},
                        "institutions": [{"display_name": "MIT"}],
                    },
                    {
                        "author": {"id": "A2", "display_name": "John"},
                        "institutions": [{"display_name": "MIT"}, {"display_name": "Stanford"}],
                    },
                ]
            ),
        )

        first = await server.get_paper_authors("10.1234/x", page=1, page_size=1)
        second = await server.get_paper_authors("10.1234/x", page=2, page_size=1)
        # MIT is on both authors, so it must be reported on both pages — the
        # roll-up describes the page, not the paper.
        assert first["page_institutions"] == ["MIT"]
        assert second["page_institutions"] == ["MIT", "Stanford"]
        assert second["page_institution_count"] == 2


class TestAbstractDispatch:
    """Each source keeps the abstract under a different key; nothing had ever
    asserted the returned text, only that the tool echoed `_canonical_id`."""

    @pytest.mark.asyncio
    async def test_arxiv_reads_summary(self, monkeypatch):
        stub_async(
            monkeypatch, arxiv, "get_paper", make_arxiv_paper(title="T", summary="We show that.")
        )
        result = await server.get_paper_abstract("2301.00001")
        assert result == {
            "_source": "arxiv",
            "_canonical_id": "2301.00001",
            "title": "T",
            "abstract": "We show that.",
        }

    @pytest.mark.asyncio
    async def test_biorxiv_reads_abstract(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(doi="10.1101/x", title="T", abstract="Preprint abstract."),
        )
        result = await server.get_paper_abstract("10.1101/x")
        assert result["_source"] == "biorxiv"
        assert result["abstract"] == "Preprint abstract."

    @pytest.mark.asyncio
    async def test_openalex_reconstructs_the_inverted_index(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                title="T",
                abstract_inverted_index={"Hello": [0], "inverted": [2], "world": [1]},
            ),
        )
        result = await server.get_paper_abstract("10.1234/x")
        assert result["_source"] == "openalex"
        assert result["abstract"] == "Hello world inverted"

    @pytest.mark.asyncio
    async def test_a_missing_openalex_index_is_null_not_empty_string(self, monkeypatch):
        """`reconstruct_abstract` answers "" for a missing or malformed index.
        Returning that verbatim would read as "the abstract is blank"; the tool
        normalizes it to null, which is "we don't have one"."""
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(title="T", abstract_inverted_index=None),
        )
        result = await server.get_paper_abstract("10.1234/x")
        assert result["abstract"] is None


class TestBibtexDispatch:
    """One generator per provider shape; the tool picks which. `test_bibtex.py`
    drives all three directly and never through the dispatch."""

    @pytest.mark.asyncio
    async def test_arxiv_without_journal_ref_is_misc_with_eprint(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(primary_category="cs.LG"),
        )
        result = await server.get_paper_bibtex("2301.00001")
        assert result["_source"] == "arxiv"
        assert result["bibtex"].startswith("@misc{")
        # Field names render lowercased; BibTeX field names are case-insensitive.
        assert "eprint={2301.00001}" in result["bibtex"]
        assert "archiveprefix={arXiv}" in result["bibtex"]
        assert "primaryclass={cs.LG}" in result["bibtex"]

    @pytest.mark.asyncio
    async def test_arxiv_with_journal_ref_is_article(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            make_arxiv_paper(journal_ref="Nature 615 (2023) 1-9"),
        )
        result = await server.get_paper_bibtex("2301.00001")
        assert result["bibtex"].startswith("@article{")

    @pytest.mark.asyncio
    async def test_biorxiv_preprint_is_misc_and_published_is_article(self, monkeypatch):
        base = make_biorxiv_paper(doi="10.1101/x", title="A Preprint", server="bioRxiv")

        stub_async(monkeypatch, biorxiv, "get_paper", base)
        assert (await server.get_paper_bibtex("10.1101/x"))["bibtex"].startswith("@misc{")

        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            {**base, "published_doi": "10.1038/s41586-024-07000-0"},
        )
        out = await server.get_paper_bibtex("10.1101/x")
        assert out["_source"] == "biorxiv"
        assert out["bibtex"].startswith("@article{")

    @pytest.mark.asyncio
    async def test_openalex_type_selects_the_entry(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                title="A Conference Paper",
                type="conference-paper",
                authorships=[{"author": {"display_name": "Jane Doe"}}],
            ),
        )
        result = await server.get_paper_bibtex("10.1234/x")
        assert result["_source"] == "openalex"
        assert result["bibtex"].startswith("@inproceedings{")


class TestPaperFamilyForceRefreshThreading:
    """Every provider fake in this suite absorbs `force_refresh` as `**kwargs`,
    so nothing had asserted the family threads it at all. A tool that drops it
    serves the stale record the agent explicitly asked to bypass.
    """

    @pytest.mark.asyncio
    async def test_the_four_unified_tools_thread_it(self, monkeypatch):
        for identifier, provider, attr in (
            ("2301.00001", arxiv, "get_paper"),
            ("10.1101/x", biorxiv, "get_paper"),
            ("10.1234/x", openalex, "get_work"),
        ):
            for tool in (
                server.get_paper_metadata,
                server.get_paper_authors,
                server.get_paper_abstract,
                server.get_paper_bibtex,
            ):
                calls = stub_async(
                    monkeypatch,
                    provider,
                    attr,
                    {"id": "http://arxiv.org/abs/2301.00001v1", "doi": "10.1101/x"},
                )
                await tool(identifier)
                await tool(identifier, force_refresh=True)
                assert [kw.get("force_refresh") for _, kw in calls] == [
                    False,
                    True,
                ], f"{tool.__name__} / {identifier}"

    @pytest.mark.asyncio
    async def test_the_batch_threads_it(self, monkeypatch):
        calls = stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {openalex.canonical_doi(d): {"id": "W1"} for d in dois},
        )
        await server.get_papers_metadata(identifiers=["10.1234/x"])
        await server.get_papers_metadata(identifiers=["10.1234/x"], force_refresh=True)
        assert [kw.get("force_refresh") for _, kw in calls] == [False, True]

    @pytest.mark.asyncio
    async def test_the_follow_published_chain_threads_it(self, monkeypatch):
        """The inner lookup is the one most likely to be stale: the chain is
        followed precisely when a preprint has just acquired a journal DOI."""
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(doi="10.1101/x", published_doi="10.1038/y"),
        )
        calls = stub_async(monkeypatch, openalex, "get_work", make_openalex_work(title="Journal"))

        await server.get_paper_metadata("10.1101/x", follow_published=True)
        await server.get_paper_metadata("10.1101/x", follow_published=True, force_refresh=True)
        assert [kw.get("force_refresh") for _, kw in calls] == [False, True]


class TestUnknownIdentifierAcrossTheFamily:
    """An identifier no provider claims is answered by the tool, not by a
    provider — so the message names the two shapes that work and the two
    search tools that find one, rather than a provider-specific hint."""

    @pytest.mark.asyncio
    async def test_every_unified_tool_refuses_a_freeform_label(self):
        for tool in (
            server.get_paper_metadata,
            server.get_paper_authors,
            server.get_paper_abstract,
            server.get_paper_bibtex,
        ):
            result = await tool("my reading notes")
            assert "Cannot resolve paper provider" in result["error"], tool.__name__
            assert "search_arxiv" in result["error"]
            assert "_source" not in result, f"{tool.__name__} must not claim a source"

    @pytest.mark.asyncio
    async def test_the_batch_answers_it_per_input(self):
        result = await server.get_papers_metadata(identifiers=["my reading notes"])
        entry = result["papers"][0]
        assert entry["_input"] == "my reading notes"
        assert "Cannot resolve paper provider" in entry["error"]


class TestCitedByCountReachesEveryOpenalexPath:
    """Both batch legs route through the dispatcher, so no field can reach one path only."""

    WORK: ClassVar[dict] = make_openalex_work(cited_by_count=84352)

    @pytest.mark.asyncio
    async def test_the_single_tool_carries_it(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_work", self.WORK)

        assert (await server.get_paper_metadata("10.1234/x"))["cited_by_count"] == 84352

    @pytest.mark.asyncio
    async def test_the_batch_carries_it(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {openalex.canonical_doi(d): self.WORK for d in dois},
        )

        papers_out = (await server.get_papers_metadata(identifiers=["10.1234/x"]))["papers"]
        assert papers_out[0]["cited_by_count"] == 84352

    @pytest.mark.asyncio
    async def test_the_followed_journal_version_carries_it(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(doi="10.1101/x", published_doi="10.1234/x"),
        )
        stub_async(monkeypatch, openalex, "get_work", self.WORK)

        result = await server.get_paper_metadata("10.1101/x", follow_published=True)
        assert result["_source"] == "openalex_via_biorxiv"
        assert result["cited_by_count"] == 84352

    @pytest.mark.asyncio
    async def test_a_work_without_the_field_reports_null(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_work", {"id": "W1"})

        assert (await server.get_paper_metadata("10.1234/x"))["cited_by_count"] is None

    @pytest.mark.asyncio
    async def test_the_three_paths_agree_on_the_key_set(self, monkeypatch):
        """The symmetry a formatter-per-leg batch would silently break."""
        stub_async(monkeypatch, openalex, "get_work", self.WORK)
        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {openalex.canonical_doi(d): self.WORK for d in dois},
        )
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(doi="10.1101/x", published_doi="10.1234/x"),
        )

        single = await server.get_paper_metadata("10.1234/x")
        batched = (await server.get_papers_metadata(identifiers=["10.1234/x"]))["papers"][0]
        followed = await server.get_paper_metadata("10.1101/x", follow_published=True)

        assert set(single) == set(batched) - {"_input"}
        assert set(single) <= set(followed)


class TestUntypedPaperFieldGuards:
    """Nested fields on cached records must be shape-checked before iteration or
    chaining."""

    @pytest.mark.asyncio
    async def test_authors_tolerates_null_or_non_dict_flat_authors(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            {"id": "2301.00001v1", "authors": [None, "raw", {"name": "Jane Doe"}]},
        )

        result = await server.get_paper_authors("2301.00001")
        assert result["author_count"] == 1
        assert result["authors"] == [{"name": "Jane Doe"}]

    @pytest.mark.asyncio
    async def test_biorxiv_follow_published_ignores_non_string_published_doi(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(title="T", published_doi=12345),
        )

        async def _no_openalex(doi, **kwargs):
            raise AssertionError("non-string published_doi must not trigger OpenAlex lookup")

        monkeypatch.setattr(openalex, "get_work", _no_openalex)

        result = await server.get_paper_metadata("10.1101/2024.01.01.123", follow_published=True)
        assert result["_source"] == "biorxiv"
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_get_author_drops_booleans_from_affiliation_years(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_author",
            {
                "id": "https://openalex.org/A1",
                "display_name": "Jane Doe",
                "affiliations": [
                    {
                        "institution": {"display_name": "MIT", "country_code": "US"},
                        "years": [2024, True, False, 2022],
                    }
                ],
            },
        )

        result = await server.get_author("A1")
        assert result["affiliations"][0]["years"] == [2022, 2024]
