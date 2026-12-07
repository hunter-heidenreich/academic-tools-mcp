"""The automatic OpenAlex fallback when a preprint provider fails transiently.

Regressions:
- arXiv's export edge can reject requests with HTTP 403/406 or transient
  5xx/network errors while OpenAlex still indexes the paper under its DataCite
  DOI (``10.48550/arXiv.<bare_id>``).
- bioRxiv's ``/details`` can serve empty 200s or transient errors while OpenAlex
  indexes the ``10.1101/...`` DOI directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import arxiv, biorxiv, openalex
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import (
    make_arxiv_paper,
    make_biorxiv_paper,
    make_openalex_work,
    stub_async,
)

_ARXIV_ID = "2301.00001"
_DATACITE_DOI = f"10.48550/arXiv.{_ARXIV_ID}"
_BIORXIV_DOI = "10.1101/2020.03.09.983247"

_EDGE_403_ERROR = {
    "error": (
        "arXiv refused the request (HTTP 403). "
        "Either the identifier or query is one arXiv will not resolve, or the edge is "
        "refusing this client for now. Transient — wait and retry."
    ),
    "retryable": True,
}

_EDGE_406_ERROR = {
    "error": (
        "arXiv refused the request (HTTP 406). "
        "Either the identifier or query is one arXiv will not resolve, or the edge is "
        "refusing this client for now. Transient — wait and retry."
    ),
    "retryable": True,
}

_TRANSIENT_503_ERROR = {"error": "arXiv server error (HTTP 503).", "retryable": True}

_BIORXIV_PARSE_ERROR = {
    "error": "bioRxiv returned a response that could not be parsed.",
    "retryable": True,
}

_ARXIV_WORK = make_openalex_work(
    id="https://openalex.org/W4316000001",
    doi=f"https://doi.org/{_DATACITE_DOI}",
    title="Attention Is All You Need (Preprint)",
    publication_year=2023,
    publication_date="2023-01-01",
    type="preprint",
    authorships=[
        {
            "author": {"id": "https://openalex.org/A1", "display_name": "Ada Lovelace"},
            "author_position": "first",
            "institutions": [{"display_name": "Analytical Engine Lab"}],
        }
    ],
    abstract_inverted_index={"Transformers": [0], "scale": [1], "well.": [2]},
)

_BIORXIV_WORK = make_openalex_work(
    id="https://openalex.org/W3010960204",
    doi=f"https://doi.org/{_BIORXIV_DOI}",
    title="Inhibition of SARS-CoV-2 infection",
    publication_year=2020,
    publication_date="2020-03-12",
    type="preprint",
    authorships=[
        {
            "author": {"id": "https://openalex.org/A1", "display_name": "Shuai Xia"},
            "author_position": "first",
            "institutions": [{"display_name": "Fudan University"}],
        }
    ],
    abstract_inverted_index={"Fusion": [0], "inhibitor": [1]},
)


@dataclass(frozen=True)
class _PreprintSpec:
    source: str
    identifier: str
    expected_doi: str
    unavailable_flag: str
    transient_error: dict[str, Any]
    work: dict[str, Any]
    expected_author: str
    expected_institution: str
    expected_abstract: str
    expected_bibtex_substr: str
    native_record: dict[str, Any]
    unflagged_error: dict[str, Any]


_ARXIV_SPEC = _PreprintSpec(
    source="arxiv",
    identifier=_ARXIV_ID,
    expected_doi=_DATACITE_DOI,
    unavailable_flag="arxiv_unavailable",
    transient_error=_EDGE_403_ERROR,
    work=_ARXIV_WORK,
    expected_author="Ada Lovelace",
    expected_institution="Analytical Engine Lab",
    expected_abstract="Transformers scale well.",
    expected_bibtex_substr="Attention Is All You Need",
    native_record=make_arxiv_paper(
        id=f"http://arxiv.org/abs/{_ARXIV_ID}v1",
        title="Served by arXiv",
        summary="Abstract",
        authors=[],
    ),
    unflagged_error={"error": "arXiv HTTP 400: bad request"},
)

_BIORXIV_SPEC = _PreprintSpec(
    source="biorxiv",
    identifier=_BIORXIV_DOI,
    expected_doi=_BIORXIV_DOI,
    unavailable_flag="biorxiv_unavailable",
    transient_error=_BIORXIV_PARSE_ERROR,
    work=_BIORXIV_WORK,
    expected_author="Shuai Xia",
    expected_institution="Fudan University",
    expected_abstract="Fusion inhibitor",
    expected_bibtex_substr="Inhibition of SARS-CoV-2 infection",
    native_record=make_biorxiv_paper(doi=_BIORXIV_DOI, title="t", authors=[], server="biorxiv"),
    unflagged_error={"error": "bioRxiv HTTP 403: denied"},
)

_PREPRINTS = [
    pytest.param(_ARXIV_SPEC, id="arxiv"),
    pytest.param(_BIORXIV_SPEC, id="biorxiv"),
]


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    spec: _PreprintSpec,
    preprint_result: dict[str, Any],
    openalex_result: dict[str, Any],
) -> list[tuple[str, bool]]:
    """Stub the preprint provider (singleton + arXiv batch) and OpenAlex.

    Returns the list of ``(doi, force_refresh)`` calls made to ``openalex.get_work``.
    """
    asked: list[tuple[str, bool]] = []

    if spec.source == "arxiv":
        stub_async(monkeypatch, arxiv, "get_paper", preprint_result)
        stub_async(
            monkeypatch,
            arxiv,
            "get_papers_batch",
            lambda ids, **kw: {arxiv.canonical_arxiv_id(i): dict(preprint_result) for i in ids},
        )
    else:
        stub_async(monkeypatch, biorxiv, "get_paper", preprint_result)

    async def fake_openalex(doi: str, *, force_refresh: bool = False) -> dict[str, Any]:
        asked.append((doi, force_refresh))
        return dict(openalex_result)

    monkeypatch.setattr(openalex, "get_work", fake_openalex)
    return asked


@pytest.mark.parametrize("spec", _PREPRINTS)
class TestFallsBackOnUpstreamTransient:
    @pytest.mark.asyncio
    async def test_metadata(self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec) -> None:
        asked = _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_paper_metadata(spec.identifier)

        assert asked == [(spec.expected_doi, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert result["title"] == spec.work["title"]
        assert result[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_authors(self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec) -> None:
        _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_paper_authors(spec.identifier)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert result["authors"][0]["name"] == spec.expected_author
        assert result["page_institutions"] == [spec.expected_institution]
        assert result[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_abstract(self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec) -> None:
        _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_paper_abstract(spec.identifier)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert result["abstract"] == spec.expected_abstract
        assert result[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_bibtex(self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec) -> None:
        _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_paper_bibtex(spec.identifier)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert spec.expected_bibtex_substr in result["bibtex"]
        assert result[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_batch(self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec) -> None:
        asked = _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_papers_metadata([spec.identifier])

        assert asked == [(spec.expected_doi, False)]
        entry = result["papers"][0]
        assert entry["_input"] == spec.identifier
        assert entry["_source"] == "openalex"
        assert entry["_canonical_id"] == spec.identifier
        assert entry["title"] == spec.work["title"]
        assert entry[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_follow_published_does_not_chain_from_a_fallback(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        asked = _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await server.get_paper_metadata(spec.identifier, follow_published=True)

        assert asked == [(spec.expected_doi, False)], "only the fallback lookup; no journal chain"
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert result[spec.unavailable_flag] is True
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_a_served_preprint_record_carries_no_flag(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        asked = _serve(monkeypatch, spec, spec.native_record, spec.work)

        result = await server.get_paper_metadata(spec.identifier)

        assert asked == []
        assert result["_source"] == spec.source
        assert spec.unavailable_flag not in result


class TestArxivTransientErrorVariants:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(_EDGE_403_ERROR, id="edge_403"),
            pytest.param(_EDGE_406_ERROR, id="edge_406"),
            pytest.param(_TRANSIENT_503_ERROR, id="http_503"),
        ],
    )
    async def test_every_transient_arxiv_error_triggers_fallback(
        self, monkeypatch: pytest.MonkeyPatch, error: dict[str, Any]
    ) -> None:
        asked = _serve(monkeypatch, _ARXIV_SPEC, error, _ARXIV_WORK)

        result = await server.get_paper_metadata(_ARXIV_ID)

        assert asked == [(_DATACITE_DOI, False)]
        assert result["_source"] == "openalex"
        assert result["arxiv_unavailable"] is True


class TestDataCiteDoiConstruction:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("identifier", "expected_canonical", "expected_doi"),
        [
            pytest.param("2301.00001", "2301.00001", "10.48550/arXiv.2301.00001", id="new_bare"),
            pytest.param(
                "2301.00001v2", "2301.00001v2", "10.48550/arXiv.2301.00001", id="new_versioned"
            ),
            pytest.param(
                "hep-th/9901001",
                "hep-th/9901001",
                "10.48550/arXiv.hep-th/9901001",
                id="old_bare",
            ),
            pytest.param(
                "hep-th/9901001v1",
                "hep-th/9901001v1",
                "10.48550/arXiv.hep-th/9901001",
                id="old_versioned",
            ),
        ],
    )
    async def test_strips_version_suffix_for_openalex_lookup(
        self,
        monkeypatch: pytest.MonkeyPatch,
        identifier: str,
        expected_canonical: str,
        expected_doi: str,
    ) -> None:
        asked = _serve(monkeypatch, _ARXIV_SPEC, _EDGE_403_ERROR, _ARXIV_WORK)

        result = await server.get_paper_metadata(identifier)

        assert asked == [(expected_doi, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == expected_canonical
        assert result["arxiv_unavailable"] is True


class TestForceRefreshPropagation:
    @pytest.mark.asyncio
    async def test_singleton_propagates_force_refresh(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked = _serve(monkeypatch, _ARXIV_SPEC, _EDGE_403_ERROR, _ARXIV_WORK)

        result = await server.get_paper_metadata(_ARXIV_ID, force_refresh=True)

        assert asked == [(_DATACITE_DOI, True)]
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_batch_propagates_force_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        asked = _serve(monkeypatch, _ARXIV_SPEC, _EDGE_403_ERROR, _ARXIV_WORK)

        result = await server.get_papers_metadata([_ARXIV_ID], force_refresh=True)

        assert asked == [(_DATACITE_DOI, True)]
        assert result["papers"][0]["arxiv_unavailable"] is True


class TestDoesNotFallBack:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    @pytest.mark.parametrize(
        "kind",
        ["not_found", "backpressure", "quota", "unflagged"],
    )
    async def test_non_upstream_transient_errors_stay_preprint_errors(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec, kind: str
    ) -> None:
        error_by_kind: dict[str, dict[str, Any]] = {
            "not_found": {"error": f"No paper found for: {spec.identifier}", "not_found": True},
            "backpressure": {
                "error": "Local backpressure",
                "retryable": True,
                "backpressure": True,
            },
            "quota": {"error": "quota spent", "retryable": True, "quota_exhausted": True},
            "unflagged": spec.unflagged_error,
        }
        error = error_by_kind[kind]
        asked = _serve(monkeypatch, spec, error, spec.work)

        result = await server.get_paper_metadata(spec.identifier)

        assert asked == []
        assert result["error"] == error["error"]
        assert "suggestion" in result
        assert "openalex_fallback_retryable" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                {"error": f"No paper found for arXiv ID: {_ARXIV_ID}", "not_found": True},
                id="not_found",
            ),
            pytest.param(
                {"error": "Local backpressure", "retryable": True, "backpressure": True},
                id="backpressure",
            ),
            pytest.param(
                {"error": "quota spent", "retryable": True, "quota_exhausted": True},
                id="quota",
            ),
        ],
    )
    async def test_arxiv_batch_non_upstream_transient_errors_do_not_fall_back(
        self, monkeypatch: pytest.MonkeyPatch, error: dict[str, Any]
    ) -> None:
        asked = _serve(monkeypatch, _ARXIV_SPEC, error, _ARXIV_WORK)

        result = await server.get_papers_metadata([_ARXIV_ID])

        assert asked == []
        entry = result["papers"][0]
        assert entry["error"] == error["error"]
        assert "suggestion" in entry
        assert "openalex_fallback_retryable" not in entry


class TestOpenAlexAlsoFails:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    async def test_a_transient_openalex_failure_is_flagged(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        _serve(
            monkeypatch, spec, spec.transient_error, {"error": "OpenAlex 503", "retryable": True}
        )

        result = await server.get_paper_bibtex(spec.identifier)

        assert result["error"] == spec.transient_error["error"]
        assert result["retryable"] is True
        assert result["openalex_fallback_retryable"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    async def test_a_definitive_openalex_miss_returns_the_preprint_error_unflagged(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        _serve(
            monkeypatch, spec, spec.transient_error, {"error": "No work found", "not_found": True}
        )

        result = await server.get_paper_abstract(spec.identifier)

        assert result["error"] == spec.transient_error["error"]
        assert "openalex_fallback_retryable" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    async def test_fetch_source_keeps_the_preprint_source_on_a_double_failure(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        _serve(
            monkeypatch, spec, spec.transient_error, {"error": "No work found", "not_found": True}
        )

        source, canonical, obj = await paper._fetch_source(spec.identifier)

        assert source == spec.source
        assert canonical == spec.identifier
        assert "suggestion" not in obj  # still un-enriched

    @pytest.mark.asyncio
    async def test_arxiv_batch_transient_openalex_failure_is_flagged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(
            monkeypatch,
            _ARXIV_SPEC,
            _EDGE_403_ERROR,
            {"error": "OpenAlex HTTP 503", "retryable": True},
        )

        result = await server.get_papers_metadata([_ARXIV_ID])

        entry = result["papers"][0]
        assert entry["_input"] == _ARXIV_ID
        assert entry["error"] == _EDGE_403_ERROR["error"]
        assert entry["retryable"] is True
        assert entry["openalex_fallback_retryable"] is True

    @pytest.mark.asyncio
    async def test_arxiv_batch_definitive_openalex_miss_returns_the_arxiv_error_unflagged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _serve(
            monkeypatch,
            _ARXIV_SPEC,
            _EDGE_403_ERROR,
            {"error": "No work found", "not_found": True},
        )

        result = await server.get_papers_metadata([_ARXIV_ID])

        entry = result["papers"][0]
        assert entry["_input"] == _ARXIV_ID
        assert entry["error"] == _EDGE_403_ERROR["error"]
        assert "openalex_fallback_retryable" not in entry
