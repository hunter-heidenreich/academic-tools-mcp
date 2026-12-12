"""Routing tests for non-DOI paper identifiers in ``tools/paper.py``.

Covers PMID, PMCID, OpenAlex work ID, and ACL Anthology ID/URL/hosted-DOI
routing so every spelling of a paper resolves to a single canonical identity.
"""

from dataclasses import dataclass

import pytest

from academic_tools_mcp.providers import acl, arxiv, openalex
from academic_tools_mcp.store import cache
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import (
    make_acl_record,
    make_arxiv_paper,
    make_openalex_work,
    stub_async,
    stub_async_fail,
)


@dataclass(frozen=True)
class _ResolverSpec:
    name: str
    resolver_attr: str
    primary_input: str
    spellings: tuple[str, ...]
    missing_input: str
    transient_hint: str
    missing_id_in_error: str | None = None


_PMID_SPEC = _ResolverSpec(
    name="pmid",
    resolver_attr="resolve_pmid",
    primary_input="pmid:20079334",
    spellings=("20079334", "pmid:20079334"),
    missing_input="pmid:99999999",
    transient_hint="",
)
_WORK_ID_SPEC = _ResolverSpec(
    name="work_id",
    resolver_attr="resolve_work_id",
    primary_input="W4312223440",
    spellings=("W4312223440", "openalex:W4312223440", "https://openalex.org/W4312223440"),
    missing_input="W4312223440",
    transient_hint="openalex.org",
    missing_id_in_error="W4312223440",
)
_RESOLVERS = [pytest.param(_PMID_SPEC, id="pmid"), pytest.param(_WORK_ID_SPEC, id="work_id")]
_DOI_MAPPING = {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W4312223440"}


def _stub_resolver(monkeypatch, resolver_attr: str, mapping, *, work=None):
    """Route ``openalex.<resolver_attr>`` through *mapping* and answer ``get_work``."""
    calls = stub_async(monkeypatch, openalex, resolver_attr, mapping)
    stub_async(
        monkeypatch,
        openalex,
        "get_work",
        lambda doi, **kw: dict(
            work or {}, doi=None if openalex.is_work_id(doi) else f"https://doi.org/{doi}"
        ),
    )
    return calls


@pytest.mark.parametrize("spec", _RESOLVERS)
class TestOpenAlexIdRouting:
    """PMIDs and OpenAlex work IDs trade for their DOI before dispatch so every
    spelling shares one cache identity and ``_canonical_id``."""

    @pytest.mark.asyncio
    async def test_every_spelling_agrees_with_the_doi(self, monkeypatch, spec: _ResolverSpec):
        _stub_resolver(monkeypatch, spec.resolver_attr, _DOI_MAPPING)
        via_doi = await paper.get_paper_metadata("10.1234/x")

        for spelling in spec.spellings:
            via_id = await paper.get_paper_metadata(spelling)
            assert via_id["_source"] == "openalex"
            assert via_id["_canonical_id"] == via_doi["_canonical_id"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_a_doi_or_arxiv_id_never_costs_a_lookup(self, monkeypatch, spec: _ResolverSpec):
        calls = _stub_resolver(monkeypatch, spec.resolver_attr, _DOI_MAPPING)
        stub_async(monkeypatch, arxiv, "get_paper", make_arxiv_paper(title="T"))

        await paper.get_paper_metadata("10.1234/x")
        await paper.get_paper_metadata("2301.00001v1")

        assert calls == []

    @pytest.mark.asyncio
    async def test_doi_less_record_routes_by_work_id_across_all_tools(
        self, monkeypatch, spec: _ResolverSpec
    ):
        _stub_resolver(
            monkeypatch,
            spec.resolver_attr,
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
            work=make_openalex_work(
                id="https://openalex.org/W4312223440",
                title="NeurIPS Workshop Paper",
                type="conference-paper",
                authorships=[{"author": {"display_name": "Ada Lovelace", "id": "A1"}}],
                abstract_inverted_index={"Deep": [0], "learning": [1]},
            ),
        )

        meta = await paper.get_paper_metadata(spec.primary_input)
        authors = await paper.get_paper_authors(spec.primary_input)
        abstract = await paper.get_paper_abstract(spec.primary_input)
        bibtex = await paper.get_paper_bibtex(spec.primary_input)
        batch = await paper.get_papers_metadata([spec.primary_input])

        for out in (meta, authors, abstract, bibtex, batch["papers"][0]):
            assert out["_source"] == "openalex"
            assert out["_canonical_id"] == "w4312223440"
        assert meta["doi"] is None
        assert meta["title"] == "NeurIPS Workshop Paper"
        assert authors["authors"][0]["name"] == "Ada Lovelace"
        assert abstract["abstract"] == "Deep learning"
        assert "@inproceedings{" in bibtex["bibtex"]
        assert batch["papers"][0]["_input"] == spec.primary_input

    @pytest.mark.asyncio
    async def test_record_without_doi_or_work_id_is_definitive_miss(
        self, monkeypatch, spec: _ResolverSpec
    ):
        _stub_resolver(monkeypatch, spec.resolver_attr, {"doi": None, "openalex_id": None})

        result = await paper.get_paper_metadata(spec.primary_input)

        assert result["not_found"] is True
        assert "import_paper" in result["suggestion"]
        if spec.missing_id_in_error:
            assert spec.missing_id_in_error in result["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error_payload", "flag"),
        [
            pytest.param(
                {"error": "No work found", "not_found": True}, "not_found", id="not_found"
            ),
            pytest.param({"error": "OpenAlex 503", "retryable": True}, "retryable", id="transient"),
        ],
    )
    async def test_provider_error_is_forwarded_with_suggestion(
        self, monkeypatch, spec: _ResolverSpec, error_payload, flag
    ):
        _stub_resolver(monkeypatch, spec.resolver_attr, error_payload)

        result = await paper.get_paper_metadata(spec.missing_input)

        assert result[flag] is True
        assert "suggestion" in result
        if flag == "retryable" and spec.transient_hint:
            assert spec.transient_hint in result["suggestion"]

    @pytest.mark.asyncio
    async def test_batch_routes_and_reports_unresolvable_in_its_own_slot(
        self, monkeypatch, spec: _ResolverSpec
    ):
        stub_async(
            monkeypatch,
            openalex,
            "get_works_batch",
            lambda dois, **kw: {
                d: make_openalex_work(id="W1", doi=f"https://doi.org/{d}", title="T") for d in dois
            },
        )
        _stub_resolver(monkeypatch, spec.resolver_attr, _DOI_MAPPING)
        ok = await paper.get_papers_metadata([spec.primary_input])
        assert ok["papers"][0]["_input"] == spec.primary_input
        assert ok["papers"][0]["_canonical_id"] == "10.1234/x"

        _stub_resolver(
            monkeypatch, spec.resolver_attr, {"error": "No work found", "not_found": True}
        )
        mixed = await paper.get_papers_metadata([spec.missing_input, "10.1234/x"])
        bad, good = mixed["papers"]
        assert bad["_input"] == spec.missing_input
        assert bad["not_found"] is True
        assert good["_canonical_id"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_authors_abstract_and_bibtex_accept_resolved_id(
        self, monkeypatch, spec: _ResolverSpec
    ):
        _stub_resolver(
            monkeypatch,
            spec.resolver_attr,
            _DOI_MAPPING,
            work=make_openalex_work(
                title="A Great Work",
                publication_year=2020,
                authorships=[{"author": {"display_name": "Ada Lovelace", "id": "A1"}}],
                abstract_inverted_index={"Hello": [0], "world": [1]},
            ),
        )

        authors = await paper.get_paper_authors(spec.primary_input)
        abstract = await paper.get_paper_abstract(spec.primary_input)
        bibtex = await paper.get_paper_bibtex(spec.primary_input)

        assert authors["authors"][0]["name"] == "Ada Lovelace"
        assert abstract["abstract"] == "Hello world"
        assert "Lovelace" in bibtex["bibtex"]
        assert authors["_canonical_id"] == abstract["_canonical_id"] == "10.1234/x"


class TestOpenAlexIdSpecifics:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("work", "expected_pmid"),
        [
            ({"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"}}, "20079334"),
            (None, None),
        ],
        ids=["present", "absent"],
    )
    async def test_metadata_surfaces_pmid_or_null(self, monkeypatch, work, expected_pmid):
        _stub_resolver(monkeypatch, "resolve_pmid", _DOI_MAPPING, work=work)

        result = await paper.get_paper_metadata("10.1234/x")
        assert result["pmid"] == expected_pmid

    @pytest.mark.asyncio
    @pytest.mark.parametrize("label", ["W1", "W2024", "W1234567"])
    async def test_a_short_bare_id_stays_a_freeform_import_label(self, monkeypatch, label):
        """``is_work_id``'s two tiers: claiming a sub-live-range run hijacks a label."""
        calls = _stub_resolver(monkeypatch, "resolve_work_id", _DOI_MAPPING)

        result = await paper.get_paper_metadata(label)

        assert calls == []
        assert "Cannot resolve paper provider" in result["error"]


class TestAclAnthologySource:
    @pytest.fixture(autouse=True)
    def _acl(self, monkeypatch):
        calls = stub_async(monkeypatch, acl, "get_paper", make_acl_record())
        stub_async_fail(
            monkeypatch, openalex, "get_work", "an Anthology paper must not reach OpenAlex"
        )
        stub_async_fail(
            monkeypatch, openalex, "get_works_batch", "an Anthology paper must not reach OpenAlex"
        )
        return calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "identifier", ["W04-1013", "https://aclanthology.org/W04-1013/", "10.18653/v1/w04-1013"]
    )
    async def test_metadata_echoes_the_anthology_id(self, identifier):
        result = await paper.get_paper_metadata(identifier)

        assert result["_source"] == "acl_anthology"
        assert result["_canonical_id"] == "W04-1013"
        assert result["booktitle"] == "Text Summarization Branches Out"
        assert result["doi"] is None
        assert (result["volume_type"], result["journal_volume"], result["journal_issue"]) == (
            "proceedings",
            None,
            None,
        )

    @pytest.mark.asyncio
    async def test_authors_abstract_bibtex_and_batch(self):
        authors = await paper.get_paper_authors("W04-1013")
        assert authors["_source"] == "acl_anthology"
        assert authors["authors"][0]["affiliation"] == "ISI"
        assert (authors["page_institutions"], authors["page_institution_count"]) == ([], 0)

        abstract = await paper.get_paper_abstract("W04-1013")
        assert (abstract["_source"], abstract["abstract"]) == ("acl_anthology", "An abstract.")

        bibtex = await paper.get_paper_bibtex("W04-1013")
        assert bibtex["bibtex"].startswith("@inproceedings{lin2004rouge,")
        assert "booktitle={Text Summarization Branches Out}" in bibtex["bibtex"]

        batch = await paper.get_papers_metadata(["W04-1013"])
        assert batch["papers"][0]["_source"] == "acl_anthology"
        assert batch["papers"][0]["_input"] == "W04-1013"

    @pytest.mark.asyncio
    async def test_fallback_crossref_never_applies(self, monkeypatch):
        stub_async(
            monkeypatch,
            acl,
            "get_paper",
            {"error": "No ACL Anthology paper: W04-1013", "not_found": True},
        )

        result = await paper.get_paper_metadata("W04-1013", fallback_crossref=True)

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

        result = await paper.get_paper_metadata("https://doi.org/10.1162/tacl.a.63")

        assert result["_source"] == "acl_anthology"
        assert result["_canonical_id"] == "2026.tacl-1.1"
        assert [args[0] for args, _ in _acl] == ["2026.tacl-1.1"]

    @pytest.mark.asyncio
    async def test_a_claimed_doi_never_asks_the_index(self, monkeypatch):
        stub_async_fail(
            monkeypatch, acl, "anthology_id_for_doi", "a routed DOI must not consult the index"
        )

        assert (await paper.get_paper_metadata("10.18653/v1/W04-1013"))["_source"] == (
            "acl_anthology"
        )


class TestPmcidPaperTools:
    @pytest.mark.asyncio
    async def test_get_paper_metadata_resolves_pmcid_and_surfaces_pmcid_field(self, monkeypatch):
        resolve_calls = stub_async(
            monkeypatch,
            openalex,
            "resolve_pmcid",
            {
                "doi": "10.1371/journal.pone.0000001",
                "openalex_id": "https://openalex.org/W4312223440",
            },
        )
        work_calls = stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                id="https://openalex.org/W4312223440",
                doi="https://doi.org/10.1371/journal.pone.0000001",
                ids={
                    "pmid": "https://pubmed.ncbi.nlm.nih.gov/17183631",
                    "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313",
                },
                title="PLOS ONE Paper",
                publication_year=2006,
                cited_by_count=50,
            ),
        )

        result = await paper.get_paper_metadata("PMC1762313")

        assert openalex.normalize_pmcid(resolve_calls[0][0][0]) == "PMC1762313"
        assert work_calls[0][0][0] == "10.1371/journal.pone.0000001"
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == "10.1371/journal.pone.0000001"
        assert result["pmid"] == "17183631"
        assert result["pmcid"] == "PMC1762313"
        assert result["title"] == "PLOS ONE Paper"

    @pytest.mark.asyncio
    async def test_get_papers_metadata_prebatches_pmcids(self, monkeypatch):
        def _batch_pmcids(pmcids, *, force_refresh=False):
            for raw, doi in zip(pmcids, ["10.1234/a", "10.1234/b"], strict=True):
                cache.put(
                    openalex.NAMESPACE,
                    "pmcids",
                    openalex.canonical_pmcid(raw),
                    {"doi": doi, "openalex_id": "https://openalex.org/W1"},
                )
            return {}

        batched = stub_async(monkeypatch, openalex, "resolve_pmcids_batch", _batch_pmcids)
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

        result = await paper.get_papers_metadata(["PMC100", "PMC200"])

        assert [list(args[0]) for args, _ in batched] == [["PMC100", "PMC200"]]
        assert result["count"] == 2
        assert [p["pmcid"] for p in result["papers"]] == ["PMC100", "PMC200"]
