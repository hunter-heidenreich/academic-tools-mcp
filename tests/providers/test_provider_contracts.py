"""Cross-provider endpoint contract suite.

Pins the five uniform HTTP/cache/validation invariants across provider lookup
endpoints in one table-driven suite instead of duplicating them per module:

1. 404 definitive miss + negative-cache hit (1 HTTP request)
2. Bad JSON / wrong-shape 200 -> ``retryable: True``, no ``not_found``, uncached
3. 5xx / transport failure -> ``retryable: True``, uncached
4. Canonical-key alternate-spelling cache hit (1 HTTP request)
5. Path-shortening / invalid-ID refusal -> ``not_found: True``, 0 HTTP requests, uncached
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from academic_tools_mcp.providers import (
    acl,
    arxiv,
    biorxiv,
    crossref,
    openalex,
    opencitations,
    paperswithcode as pwc,
    wikipedia,
)
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON,
    Resp,
    stub_json_responses,
    stub_no_network,
    stub_text_responses,
)
from tests.helpers.provider_fakes import make_crossref_work, make_openalex_work

_ACL_P16 = b"<collection id='P16'><volume id='1'><paper id='160'><title>T</title></paper></volume></collection>"
_ARXIV_FEED = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
    "<id>http://arxiv.org/abs/2301.00001v1</id><title>T</title><summary>S</summary>"
    "<published>2023-01-01T00:00:00Z</published><updated>2023-01-01T00:00:00Z</updated>"
    "<author><name>Jane Doe</name></author></entry></feed>"
)
_ARXIV_OAI = (
    '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><GetRecord><record>'
    "<header><identifier>oai:arXiv.org:1706.03762</identifier></header><metadata>"
    '<arXivRaw xmlns="http://arxiv.org/OAI/arXivRaw/"><id>1706.03762</id>'
    "<submitter>L</submitter><version version='v1'><date>Mon, 12 Jun 2017 17:51:34 GMT</date>"
    "<size>1kb</size></version><title>T</title></arXivRaw></metadata></record></GetRecord></OAI-PMH>"
)
_BIORXIV_COL = {"collection": [{"doi": "10.1101/2024.01.01.573838", "title": "T", "version": "1"}]}
_BIORXIV_PUBS = {"collection": [{"published_journal": "Nature", "published_date": "2024-06-01"}]}
_CROSSREF_WORK = {"message": make_crossref_work(DOI="10.1234/x")}
_CROSSREF_AGENCY = {
    "message": {"DOI": "10.1234/x", "agency": {"id": "crossref", "label": "Crossref"}}
}
_OA_AUTHOR = {"id": "https://openalex.org/A1", "display_name": "Jane Doe"}
_OA_INST = {"id": "https://openalex.org/I27837315", "display_name": "University of Michigan"}
_OC_BAD = (BAD_JSON, None, 5, "a string", True, {"status": "ok"})
_OC_ALTS = (
    "10.1038/nature12373",
    "doi:10.1038/NATURE12373",
    "  https://doi.org/10.1038/nature12373  ",
    "http://dx.doi.org/10.1038/Nature12373",
)
_DOI_DOTS = ("10.1234/..", "10.1038/a/..", "10.1234/.", "10.1234/a/../b")
_WIKI_SUMMARY = {
    "type": "standard",
    "title": "Cytochrome P450",
    "titles": {"canonical": "Cytochrome_P450"},
}


def _oc_rec(field: str) -> list[dict[str, str]]:
    return [
        {
            "oci": "1-2",
            field: "doi:10.5555/other",
            "creation": "2020-01-01",
            "journal_sc": "no",
            "author_sc": "no",
        }
    ]


@dataclass(frozen=True)
class ProviderEndpointSpec:
    """Declarative specification for one provider lookup endpoint."""

    id: str
    provider: Any
    fetch: Callable[[str], Awaitable[dict[str, Any]]]
    entity: str
    sample_id: str
    canonical_id: str
    good: Any = None
    alts: tuple[str, ...] = ()
    is_text: bool = False
    not_found: Any = None
    not_found_msg: str | None = None
    bad_bodies: tuple[Any, ...] = ()
    invalid_ids: tuple[str, ...] = ()
    invalid_key: Callable[[str], str] | None = None
    check_transport: bool = True

    @property
    def namespace(self) -> str:
        return self.provider.NAMESPACE


S = ProviderEndpointSpec
SPECS: tuple[ProviderEndpointSpec, ...] = (
    S(
        "openalex.get_work",
        openalex,
        openalex.get_work,
        "works",
        "10.9999/does-not-exist",
        "10.9999/does-not-exist",
        good=make_openalex_work(doi="https://doi.org/10.9999/does-not-exist"),
        not_found=Resp(404),
        not_found_msg="No work found for DOI",
        bad_bodies=(BAD_JSON, {"status": "ok"}, []),
        invalid_ids=("10.1000/.", "10.1000/a/..", "10.1000/../b", "", "   ", "doi:", "DOI: "),
        invalid_key=lambda _x: "",
    ),
    S(
        "openalex.get_author",
        openalex,
        openalex.get_author,
        "authors",
        "https://orcid.org/0000-0001-6187-6610",
        "0000-0001-6187-6610",
        good=_OA_AUTHOR,
        alts=("orcid:0000-0001-6187-6610", "0000-0001-6187-6610"),
        not_found=Resp(404),
        not_found_msg="No author found",
        bad_bodies=(BAD_JSON, {"status": "ok"}, []),
        invalid_ids=(".", "..", "", "   ", "a/../b", "./A1", "A1/.."),
    ),
    S(
        "openalex.get_institution",
        openalex,
        openalex.get_institution,
        "institutions",
        "I27837315",
        "i27837315",
        good=_OA_INST,
        alts=("https://openalex.org/institutions/I27837315",),
        not_found=Resp(404, {}),
    ),
    S(
        "openalex.resolve_pmid",
        openalex,
        openalex.resolve_pmid,
        "pmids",
        "20079334",
        "20079334",
        good=make_openalex_work(),
        alts=("https://pubmed.ncbi.nlm.nih.gov/20079334/",),
        not_found=Resp(404),
        not_found_msg="No work found for PMID",
        bad_bodies=(BAD_JSON,),
    ),
    S(
        "openalex.resolve_work_id",
        openalex,
        openalex.resolve_work_id,
        "work_ids",
        "W4312223440",
        "w4312223440",
        good=make_openalex_work(),
        alts=("openalex:w4312223440", "https://openalex.org/W4312223440"),
        not_found=Resp(404),
        not_found_msg="No work found for OpenAlex ID",
        bad_bodies=(BAD_JSON,),
    ),
    S(
        "crossref.get_work",
        crossref,
        crossref.get_work,
        "works",
        "10.1234/x",
        "10.1234/x",
        good=_CROSSREF_WORK,
        bad_bodies=(
            BAD_JSON,
            {"status": "ok"},
            None,
            5,
            "a string",
            [1, 2, 3],
            True,
            {"message": "x"},
        ),
        invalid_ids=_DOI_DOTS,
    ),
    S(
        "crossref.get_agency",
        crossref,
        crossref.get_agency,
        "agency",
        "10.1234/x",
        "10.1234/x",
        good=_CROSSREF_AGENCY,
        alts=("10.1234/X",),
        not_found=Resp(404, {}),
        bad_bodies=({"message": {"DOI": "10.1234/x"}},),
    ),
    S(
        "opencitations.get_references",
        opencitations,
        opencitations.get_references,
        "references",
        "10.1038/Nature12373",
        "10.1038/nature12373",
        good=_oc_rec("cited"),
        alts=_OC_ALTS,
        not_found=Resp(404),
        not_found_msg="references",
        bad_bodies=_OC_BAD,
        invalid_ids=_DOI_DOTS,
    ),
    S(
        "opencitations.get_citations",
        opencitations,
        opencitations.get_citations,
        "citations",
        "10.1038/Nature12373",
        "10.1038/nature12373",
        good=_oc_rec("citing"),
        alts=_OC_ALTS,
        not_found=Resp(404),
        not_found_msg="citations",
        bad_bodies=_OC_BAD,
        invalid_ids=_DOI_DOTS,
    ),
    S(
        "opencitations.get_reference_count",
        opencitations,
        opencitations.get_reference_count,
        "reference-count",
        "10.1234/x",
        "10.1234/x",
        good=[{"count": "7"}],
        bad_bodies=([],),
        invalid_ids=("10.1234/..",),
    ),
    S(
        "opencitations.get_citation_count",
        opencitations,
        opencitations.get_citation_count,
        "citation-count",
        "10.1234/x",
        "10.1234/x",
        good=[{"count": "7"}],
        bad_bodies=([],),
        invalid_ids=("10.1234/..",),
    ),
    S(
        "wikipedia.get_summary",
        wikipedia,
        wikipedia.get_summary,
        "summaries",
        "Cytochrome P450",
        "Cytochrome_P450",
        good=_WIKI_SUMMARY,
        alts=("Cytochrome_P450", "  cytochrome  P450 "),
        not_found=(404, {"title": "Not found."}),
        bad_bodies=(
            BAD_JSON,
            {},
            {"status": "ok"},
            {"title": "X"},
            {"type": "standard"},
            {"title": "   ", "type": "standard"},
            {"title": "X", "type": "   "},
            {"title": None, "type": "standard"},
            {"title": "X", "type": 42},
        ),
        invalid_ids=("..", ".", " .. ", "", "   ", "___"),
        invalid_key=wikipedia.canonical_title,
    ),
    S(
        "pwc.get_paper",
        pwc,
        pwc.get_paper,
        "papers",
        "1706.03762",
        "1706.03762",
        good={"id": "755", "arxiv_id": "1706.03762", "title": "Attention"},
        alts=("1706.03762v3", "https://arxiv.org/abs/1706.03762"),
        not_found=(404, {"detail": "Not found"}),
        bad_bodies=(
            BAD_JSON,
            None,
            [],
            "a string",
            {"id": "1"},
            {"title": "No id"},
            {"id": True, "title": "b"},
        ),
        invalid_ids=("10.1234/example",),
    ),
    S(
        "pwc.get_task",
        pwc,
        pwc.get_task,
        "tasks",
        "machine-translation",
        "machine-translation",
        good={"id": "6", "name": "Machine Translation"},
        invalid_ids=(" ?? ",),
    ),
    S(
        "pwc.get_leaderboard",
        pwc,
        pwc.get_leaderboard,
        "datasets",
        "nope",
        "nope",
        not_found=(404, {}),
        check_transport=False,
    ),
    S(
        "acl.get_paper",
        acl,
        acl.get_paper,
        "papers",
        "P16-1160",
        "P16-1160",
        good=(200, _ACL_P16),
        is_text=True,
        bad_bodies=(
            b"<collection id='P16'><volume",
            b"<html>rate limited</html>",
            b"<collection id='W04'><volume id='1'/></collection>",
            b"<collection id='P16'></collection>",
        ),
        invalid_ids=("10.1038/nature12373",),
    ),
    S(
        "acl.download_pdf",
        acl,
        acl.download_pdf,
        "downloads",
        "P16-1160",
        "P16-1160",
        is_text=True,
        invalid_ids=("10.1038/nature12373",),
        check_transport=False,
    ),
    S(
        "arxiv.get_paper",
        arxiv,
        arxiv.get_paper,
        "papers",
        "2301.00001",
        "2301.00001",
        good=_ARXIV_FEED,
        is_text=True,
        bad_bodies=("<feed><entry></fe",),
    ),
    S(
        "arxiv.get_versions",
        arxiv,
        arxiv.get_versions,
        "versions",
        "arXiv:1706.03762v3",
        "1706.03762",
        good=_ARXIV_OAI,
        alts=("1706.03762",),
        is_text=True,
        bad_bodies=(
            "<OAI-PMH><GetRec",
            '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"><GetRecord/></OAI-PMH>',
        ),
        invalid_ids=("../../2301.00001",),
    ),
    S(
        "arxiv.get_html",
        arxiv,
        arxiv.get_html,
        "html",
        "1706.03762v7",
        "1706.03762v7",
        good="<html></html>",
        is_text=True,
        invalid_ids=("../../2301.00001",),
    ),
    S(
        "biorxiv.get_paper",
        biorxiv,
        biorxiv.get_paper,
        "papers",
        "10.1101/2024.01.01.573838",
        "10.1101/2024.01.01.573838",
        good=_BIORXIV_COL,
        alts=("https://www.BIORXIV.org/content/10.1101/2024.01.01.573838v2.full.pdf",),
        invalid_ids=(
            "10.1101/..",
            "10.1101/x/..",
            "10.1101/2024.01.01.573838/../../na",
            "10.1101/.",
            "10.1101/",
            "",
            "   ",
            "doi:",
        ),
        invalid_key=biorxiv.canonical_key,
    ),
    S(
        "biorxiv.get_publication",
        biorxiv,
        lambda doi: biorxiv.get_publication(doi, "biorxiv"),
        "pubs",
        "10.1101/2024.01.01.573838",
        "10.1101/2024.01.01.573838",
        good=_BIORXIV_PUBS,
        bad_bodies=({"collection": "nope"}, [], BAD_JSON),
        invalid_ids=("10.1101/",),
        invalid_key=biorxiv.canonical_key,
    ),
)


def _stub(monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec, *responses: Any):
    fn = stub_text_responses if spec.is_text else stub_json_responses
    return fn(monkeypatch, *responses, provider=spec.provider)


_NOT_FOUND_SPECS = [s for s in SPECS if s.not_found is not None]
_BAD_BODY_CASES = [
    pytest.param(spec, body, id=f"{spec.id}-{i}")
    for spec in SPECS
    for i, body in enumerate(spec.bad_bodies)
]
_TRANSPORT_SPECS = [s for s in SPECS if s.check_transport]
_ALT_SPELLING_SPECS = [s for s in SPECS if s.alts]
_INVALID_ID_CASES = [
    pytest.param(spec, bad_id, id=f"{spec.id}-{bad_id!r}")
    for spec in SPECS
    for bad_id in spec.invalid_ids
]


class TestProviderNotFoundContract:
    @pytest.mark.parametrize("spec", _NOT_FOUND_SPECS, ids=[s.id for s in _NOT_FOUND_SPECS])
    @pytest.mark.asyncio
    async def test_404_is_definitive_miss_and_negative_cached(
        self, monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec
    ):
        requests = _stub(monkeypatch, spec, spec.not_found)

        first = await spec.fetch(spec.sample_id)
        second = await spec.fetch(spec.sample_id)

        assert first["not_found"] is True
        assert "retryable" not in first
        assert "error" in first
        if spec.not_found_msg is not None:
            assert spec.not_found_msg in first["error"]
        assert first == second
        assert len(requests) == 1
        neg = cache.get_negative(spec.namespace, spec.entity, spec.canonical_id)
        assert neg is not None and neg.get("not_found") is True


class TestProviderMalformedBodyContract:
    @pytest.mark.parametrize(("spec", "body"), _BAD_BODY_CASES)
    @pytest.mark.asyncio
    async def test_bad_json_or_wrong_shape_is_retryable_and_uncached(
        self, monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec, body: Any
    ):
        requests = _stub(monkeypatch, spec, body, spec.good)

        first = await spec.fetch(spec.sample_id)
        assert first["retryable"] is True
        assert "not_found" not in first
        assert cache.get(spec.namespace, spec.entity, spec.canonical_id) is None
        assert cache.get_negative(spec.namespace, spec.entity, spec.canonical_id) is None

        second = await spec.fetch(spec.sample_id)
        assert "error" not in second
        assert len(requests) == 2


class TestProviderTransportFailureContract:
    @pytest.mark.parametrize("spec", _TRANSPORT_SPECS, ids=[s.id for s in _TRANSPORT_SPECS])
    @pytest.mark.parametrize(
        "failure", [Resp(503, {}), httpx.ConnectError("down")], ids=["http-503", "connect-error"]
    )
    @pytest.mark.asyncio
    async def test_server_or_transport_failure_is_retryable_and_uncached(
        self, monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec, failure: Any
    ):
        _stub(monkeypatch, spec, failure)

        result = await spec.fetch(spec.sample_id)

        assert result["retryable"] is True
        assert "not_found" not in result
        assert cache.get(spec.namespace, spec.entity, spec.canonical_id) is None
        assert cache.get_negative(spec.namespace, spec.entity, spec.canonical_id) is None


class TestProviderCanonicalKeyContract:
    @pytest.mark.parametrize("spec", _ALT_SPELLING_SPECS, ids=[s.id for s in _ALT_SPELLING_SPECS])
    @pytest.mark.asyncio
    async def test_alternate_spellings_share_one_cached_fetch(
        self, monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec
    ):
        requests = _stub(monkeypatch, spec, spec.good)

        first = await spec.fetch(spec.sample_id)
        assert "error" not in first
        for spelling in spec.alts:
            assert await spec.fetch(spelling) == first

        assert len(requests) == 1


class TestProviderInvalidIdContract:
    @pytest.mark.parametrize(("spec", "bad_id"), _INVALID_ID_CASES)
    @pytest.mark.asyncio
    async def test_invalid_or_path_shortening_id_refused_without_network_or_cache(
        self, monkeypatch: pytest.MonkeyPatch, spec: ProviderEndpointSpec, bad_id: str
    ):
        stub_no_network(monkeypatch, provider=spec.provider)

        result = await spec.fetch(bad_id)

        assert result["not_found"] is True
        assert "retryable" not in result
        key = spec.invalid_key(bad_id) if spec.invalid_key else bad_id
        assert cache.get(spec.namespace, spec.entity, key) is None
        assert cache.get_negative(spec.namespace, spec.entity, key) is None
