"""Routing tests for non-DOI paper identifiers in ``tools/paper.py``.

Covers PMID, PMCID, OpenAlex work ID, and ACL Anthology ID/URL/hosted-DOI
routing so every spelling of a paper resolves to a single canonical identity.
"""

from typing import ClassVar

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import acl, arxiv, openalex
from academic_tools_mcp.store import cache
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import (
    make_acl_record,
    make_arxiv_paper,
    make_openalex_work,
    stub_async,
)


def _stub_pmid(monkeypatch, mapping, *, work=None):
    """Route ``resolve_pmid`` through *mapping* and answer ``get_work`` with *work*.

    Patches the provider module object, which every importer shares — the seam
    itself, not a passthrough wrapper in ``app`` that exists only to be patched.
    """
    calls: list[str] = []

    async def fake_resolve_pmid(pmid, **kwargs):
        calls.append(pmid)
        return mapping

    async def fake_get_work(doi, **kwargs):
        resolved_doi = None if openalex.is_work_id(doi) else f"https://doi.org/{doi}"
        return dict(work or {}, doi=resolved_doi)

    monkeypatch.setattr(openalex, "resolve_pmid", fake_resolve_pmid)
    monkeypatch.setattr(openalex, "get_work", fake_get_work)
    return calls


class TestPmidRouting:
    """A PMID is traded for its DOI before dispatch, so the two spellings of one
    paper cannot acquire two cache identities or two ``_canonical_id`` values."""

    @pytest.mark.asyncio
    async def test_metadata_answers_under_the_doi(self, monkeypatch):
        _stub_pmid(monkeypatch, {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"})

        result = await server.get_paper_metadata("pmid:20079334")

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_pmid_and_doi_agree_on_canonical_id(self, monkeypatch):
        _stub_pmid(monkeypatch, {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"})

        via_pmid = await server.get_paper_metadata("20079334")
        via_doi = await server.get_paper_metadata("10.1234/x")

        assert via_pmid["_canonical_id"] == via_doi["_canonical_id"]

    @pytest.mark.asyncio
    async def test_metadata_surfaces_the_pmid_it_accepts(self, monkeypatch):
        _stub_pmid(
            monkeypatch,
            {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"},
            work={"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"}},
        )

        result = await server.get_paper_metadata("10.1234/x")

        assert result["pmid"] == "20079334"

    @pytest.mark.asyncio
    async def test_metadata_pmid_is_null_when_openalex_has_none(self, monkeypatch):
        _stub_pmid(monkeypatch, {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"})

        result = await server.get_paper_metadata("10.1234/x")

        assert result["pmid"] is None

    @pytest.mark.asyncio
    async def test_a_doi_never_costs_a_pmid_lookup(self, monkeypatch):
        calls = _stub_pmid(monkeypatch, {"doi": "10.1234/x", "openalex_id": "W1"})
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(title="T"))

        await server.get_paper_metadata("10.1234/x")
        await server.get_paper_metadata("2301.00001v1")

        assert calls == []

    @pytest.mark.asyncio
    async def test_unresolvable_pmid_carries_a_suggestion(self, monkeypatch):
        _stub_pmid(monkeypatch, {"error": "No work found for PMID: 99999999", "not_found": True})

        result = await server.get_paper_metadata("pmid:99999999")

        assert result.get("not_found") is True
        assert "suggestion" in result

    @pytest.mark.asyncio
    async def test_pmid_without_a_doi_routes_by_its_openalex_work_id(self, monkeypatch):
        """A PubMed paper OpenAlex indexes without a DOI still has a live work ID,
        so all paper tools answer under that canonical work ID."""
        _stub_pmid(
            monkeypatch,
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
            work={"id": "https://openalex.org/W4312223440", "title": "DOI-less PubMed Work"},
        )

        result = await server.get_paper_metadata("pmid:20079334")

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == "w4312223440"
        assert result["doi"] is None
        assert result["title"] == "DOI-less PubMed Work"

    @pytest.mark.asyncio
    async def test_pmid_without_a_doi_is_an_error_not_an_invented_key(self, monkeypatch):
        """When neither a DOI nor a usable OpenAlex work ID exists, refuse rather
        than minting a cache identity."""
        _stub_pmid(monkeypatch, {"doi": None, "openalex_id": None})

        result = await server.get_paper_metadata("pmid:20079334")

        assert result.get("not_found") is True
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_batch_routes_a_pmid_and_echoes_the_input_spelling(self, monkeypatch):
        """``_input`` is the caller's string, not the DOI it resolved to —
        otherwise an agent cannot correlate the response back to its request."""
        _stub_pmid(monkeypatch, {"doi": "10.1234/x", "openalex_id": "W1"})

        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {
                d: make_openalex_work(id="W1", doi=f"https://doi.org/{d}", title="T") for d in dois
            },
        )

        result = await server.get_papers_metadata(["pmid:20079334"])

        assert result["papers"][0]["_input"] == "pmid:20079334"
        assert result["papers"][0]["_canonical_id"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_batch_reports_an_unresolvable_pmid_in_its_own_slot(self, monkeypatch):
        """One bad identifier must not affect the others — the batch contract."""
        _stub_pmid(monkeypatch, {"error": "No work found for PMID: 99999999", "not_found": True})
        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {
                d: make_openalex_work(id="W1", doi=f"https://doi.org/{d}", title="T") for d in dois
            },
        )

        result = await server.get_papers_metadata(["pmid:99999999", "10.1234/x"])

        bad, good = result["papers"]
        assert bad["_input"] == "pmid:99999999"
        assert bad["not_found"] is True
        assert good["_canonical_id"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_authors_abstract_and_bibtex_take_a_pmid_too(self, monkeypatch):
        """All four unified tools reach a provider through ``_fetch_source``,
        which is what makes the substitution uniform rather than per-tool."""
        _stub_pmid(
            monkeypatch,
            {"doi": "10.1234/x", "openalex_id": "W1"},
            work=make_openalex_work(
                title="A Great Work",
                publication_year=2020,
                authorships=[{"author": {"display_name": "Ada Lovelace", "id": "A1"}}],
                abstract_inverted_index={"Hello": [0], "world": [1]},
            ),
        )

        authors = await server.get_paper_authors("pmid:20079334")
        abstract = await server.get_paper_abstract("pmid:20079334")
        bibtex = await server.get_paper_bibtex("pmid:20079334")

        assert authors["authors"][0]["name"] == "Ada Lovelace"
        assert abstract["abstract"] == "Hello world"
        assert "Lovelace" in bibtex["bibtex"]
        assert authors["_canonical_id"] == abstract["_canonical_id"] == "10.1234/x"


class TestAclAnthologySource:
    @pytest.fixture(autouse=True)
    def _acl(self, monkeypatch):
        seen: list[str] = []

        async def fake_get_paper(identifier, **kwargs):
            seen.append(identifier)
            return make_acl_record()

        async def no_openalex(*args, **kwargs):
            raise AssertionError("an Anthology paper must not reach OpenAlex")

        monkeypatch.setattr(acl, "get_paper", fake_get_paper)
        monkeypatch.setattr(openalex, "get_work", no_openalex)
        monkeypatch.setattr(openalex, "get_works_batch", no_openalex)
        return seen

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "identifier", ["W04-1013", "https://aclanthology.org/W04-1013/", "10.18653/v1/w04-1013"]
    )
    async def test_metadata_echoes_the_anthology_id(self, identifier):
        result = await server.get_paper_metadata(identifier)

        assert result["_source"] == "acl_anthology"
        assert result["_canonical_id"] == "W04-1013"
        assert result["booktitle"] == "Text Summarization Branches Out"
        assert result["doi"] is None

    @pytest.mark.asyncio
    async def test_metadata_carries_the_journal_fields(self):
        result = await server.get_paper_metadata("W04-1013")

        assert (result["volume_type"], result["journal_volume"], result["journal_issue"]) == (
            "proceedings",
            None,
            None,
        )

    @pytest.mark.asyncio
    async def test_authors_keep_the_symmetric_shape(self):
        result = await server.get_paper_authors("W04-1013")

        assert result["_source"] == "acl_anthology"
        assert result["authors"][0]["affiliation"] == "ISI"
        assert (result["page_institutions"], result["page_institution_count"]) == ([], 0)

    @pytest.mark.asyncio
    async def test_abstract(self):
        result = await server.get_paper_abstract("W04-1013")

        assert (result["_source"], result["abstract"]) == ("acl_anthology", "An abstract.")

    @pytest.mark.asyncio
    async def test_bibtex_is_the_anthology_generator(self):
        result = await server.get_paper_bibtex("W04-1013")

        assert result["bibtex"].startswith("@inproceedings{lin2004rouge,")
        assert "booktitle={Text Summarization Branches Out}" in result["bibtex"]

    @pytest.mark.asyncio
    async def test_batch_fetches_anthology_papers_as_singletons(self):
        result = await server.get_papers_metadata(["W04-1013"])

        assert result["papers"][0]["_source"] == "acl_anthology"
        assert result["papers"][0]["_input"] == "W04-1013"

    @pytest.mark.asyncio
    async def test_fallback_crossref_never_applies(self, monkeypatch):
        stub_async(
            monkeypatch,
            acl,
            "get_paper",
            {"error": "No ACL Anthology paper: W04-1013", "not_found": True},
        )

        result = await server.get_paper_metadata("W04-1013", fallback_crossref=True)

        assert result["suggestion"] == paper._METADATA_HINT_BY_SOURCE["acl_anthology"]
        assert "crossref_fallback_retryable" not in result

    @pytest.mark.asyncio
    async def test_a_hosted_doi_answers_from_the_anthology(self, monkeypatch, _acl):
        stub_async(
            monkeypatch,
            acl,
            "anthology_id_for_doi",
            lambda doi: "2026.tacl-1.1" if doi.endswith("10.1162/tacl.a.63") else None,
        )

        result = await server.get_paper_metadata("https://doi.org/10.1162/tacl.a.63")

        assert result["_source"] == "acl_anthology"
        assert result["_canonical_id"] == "2026.tacl-1.1"
        assert _acl == ["2026.tacl-1.1"]

    @pytest.mark.asyncio
    async def test_a_claimed_doi_never_asks_the_index(self, monkeypatch):
        async def boom(doi):
            raise AssertionError("a routed DOI must not consult the index")

        monkeypatch.setattr(acl, "anthology_id_for_doi", boom)

        assert (await server.get_paper_metadata("10.18653/v1/W04-1013"))["_source"] == (
            "acl_anthology"
        )


def _stub_work_id(monkeypatch, mapping, *, work=None):
    """Route ``resolve_work_id`` through *mapping* and answer ``get_work`` with *work*.

    Patches the provider module object, as ``_stub_pmid`` does.
    """
    calls: list[str] = []

    async def fake_resolve_work_id(work_id, **kwargs):
        calls.append(work_id)
        return mapping

    async def fake_get_work(doi, **kwargs):
        resolved_doi = None if openalex.is_work_id(doi) else f"https://doi.org/{doi}"
        return dict(work or {}, doi=resolved_doi)

    monkeypatch.setattr(openalex, "resolve_work_id", fake_resolve_work_id)
    monkeypatch.setattr(openalex, "get_work", fake_get_work)
    return calls


class TestWorkIdRouting:
    """``search_openalex`` reports an ``openalex_id`` on every hit and OpenCitations
    on every graph row, including the ~1.4% that carry no DOI. Traded for the DOI
    before dispatch, so neither spelling acquires a second cache identity."""

    MAPPING: ClassVar[dict] = {
        "doi": "10.1234/x",
        "openalex_id": "https://openalex.org/W4312223440",
    }

    @pytest.mark.asyncio
    async def test_metadata_answers_under_the_doi(self, monkeypatch):
        _stub_work_id(monkeypatch, self.MAPPING)

        result = await server.get_paper_metadata("W4312223440")

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == "10.1234/x"

    @pytest.mark.parametrize(
        "spelling",
        ["W4312223440", "openalex:W4312223440", "https://openalex.org/W4312223440"],
    )
    @pytest.mark.asyncio
    async def test_every_spelling_agrees_with_the_doi(self, monkeypatch, spelling):
        _stub_work_id(monkeypatch, self.MAPPING)

        via_id = await server.get_paper_metadata(spelling)
        via_doi = await server.get_paper_metadata("10.1234/x")

        assert via_id["_canonical_id"] == via_doi["_canonical_id"]

    @pytest.mark.asyncio
    async def test_a_doi_never_reaches_the_work_id_trade(self, monkeypatch):
        calls = _stub_work_id(monkeypatch, self.MAPPING)

        await server.get_paper_metadata("10.1234/x")

        assert calls == []

    @pytest.mark.asyncio
    async def test_a_doi_less_work_id_answers_across_all_paper_tools(self, monkeypatch):
        """Conference papers and books OpenAlex indexes without a DOI resolve under
        their canonical work ID across metadata, authors, abstract, bibtex, and batch."""
        _stub_work_id(
            monkeypatch,
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
            work=make_openalex_work(
                id="https://openalex.org/W4312223440",
                title="NeurIPS Workshop Paper",
                type="conference-paper",
                authorships=[{"author": {"display_name": "Ada Lovelace", "id": "A1"}}],
                abstract_inverted_index={"Deep": [0], "learning": [1]},
            ),
        )

        meta = await server.get_paper_metadata("https://openalex.org/W4312223440")
        authors = await server.get_paper_authors("W4312223440")
        abstract = await server.get_paper_abstract("openalex:W4312223440")
        bibtex = await server.get_paper_bibtex("W4312223440")
        batch = await server.get_papers_metadata(["https://openalex.org/W4312223440"])

        for out in (meta, authors, abstract, bibtex, batch["papers"][0]):
            assert out["_source"] == "openalex"
            assert out["_canonical_id"] == "w4312223440"
        assert meta["doi"] is None
        assert meta["title"] == "NeurIPS Workshop Paper"
        assert authors["authors"][0]["name"] == "Ada Lovelace"
        assert abstract["abstract"] == "Deep learning"
        assert "@inproceedings{" in bibtex["bibtex"]
        assert batch["papers"][0]["_input"] == "https://openalex.org/W4312223440"

    @pytest.mark.asyncio
    async def test_a_record_without_a_doi_is_a_definitive_miss_naming_the_id(self, monkeypatch):
        """When neither a DOI nor a usable work ID is returned, refuse with not_found."""
        _stub_work_id(monkeypatch, {"doi": None, "openalex_id": None})

        result = await server.get_paper_metadata("W4312223440")

        assert result["not_found"] is True
        assert "W4312223440" in result["error"]
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_provider_error_is_forwarded_with_a_suggestion(self, monkeypatch):
        _stub_work_id(monkeypatch, {"error": "OpenAlex 503", "retryable": True})

        result = await server.get_paper_metadata("W4312223440")

        assert result["retryable"] is True
        assert "openalex.org" in result["suggestion"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("label", ["W1", "W2024", "W1234567"])
    async def test_a_short_bare_id_stays_a_freeform_import_label(self, monkeypatch, label):
        """``is_work_id``'s two tiers: claiming a sub-live-range run hijacks a label."""
        calls = _stub_work_id(monkeypatch, self.MAPPING)

        result = await server.get_paper_metadata(label)

        assert calls == []
        assert "Cannot resolve paper provider" in result["error"]


class TestPmcidPaperTools:
    @pytest.mark.asyncio
    async def test_get_paper_metadata_resolves_pmcid_and_surfaces_pmcid_field(self, monkeypatch):
        async def fake_resolve(pmcid, *, force_refresh=False):
            assert openalex.normalize_pmcid(pmcid) == "PMC1762313"
            return {
                "doi": "10.1371/journal.pone.0000001",
                "openalex_id": "https://openalex.org/W4312223440",
            }

        async def fake_work(doi, *, force_refresh=False):
            assert doi == "10.1371/journal.pone.0000001"
            return make_openalex_work(
                id="https://openalex.org/W4312223440",
                doi="https://doi.org/10.1371/journal.pone.0000001",
                ids={
                    "pmid": "https://pubmed.ncbi.nlm.nih.gov/17183631",
                    "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313",
                },
                title="PLOS ONE Paper",
                publication_year=2006,
                cited_by_count=50,
            )

        monkeypatch.setattr(openalex, "resolve_pmcid", fake_resolve)
        monkeypatch.setattr(openalex, "get_work", fake_work)

        result = await server.get_paper_metadata("PMC1762313")

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == "10.1371/journal.pone.0000001"
        assert result["pmid"] == "17183631"
        assert result["pmcid"] == "PMC1762313"
        assert result["title"] == "PLOS ONE Paper"

    @pytest.mark.asyncio
    async def test_get_papers_metadata_prebatches_pmcids(self, monkeypatch):
        batched: list[list[str]] = []

        async def fake_batch_pmcids(pmcids, *, force_refresh=False):
            batched.append(list(pmcids))
            for raw, doi in zip(pmcids, ["10.1234/a", "10.1234/b"], strict=True):
                canonical = openalex.canonical_pmcid(raw)
                cache.put(
                    openalex.NAMESPACE,
                    "pmcids",
                    canonical,
                    {"doi": doi, "openalex_id": "https://openalex.org/W1"},
                )
            return {}

        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {
                d: make_openalex_work(
                    doi=f"https://doi.org/{d}",
                    ids={"pmcid": "PMC100" if d == "10.1234/a" else "PMC200"},
                    title=f"Title {d}",
                )
                for d in dois
            },
        )
        monkeypatch.setattr(openalex, "resolve_pmcids_batch", fake_batch_pmcids)

        result = await server.get_papers_metadata(["PMC100", "PMC200"])

        assert batched == [["PMC100", "PMC200"]]
        assert result["count"] == 2
        assert [p["pmcid"] for p in result["papers"]] == ["PMC100", "PMC200"]
