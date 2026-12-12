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
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Stub the preprint provider (singleton + arXiv batch) and OpenAlex."""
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

    return stub_async(monkeypatch, openalex, "get_work", openalex_result)


def _oa_calls(calls: list[tuple[tuple[Any, ...], dict[str, Any]]]) -> list[tuple[str, bool]]:
    return [(args[0], bool(kw.get("force_refresh", False))) for args, kw in calls]


@pytest.mark.parametrize("spec", _PREPRINTS)
class TestFallsBackOnUpstreamTransient:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool_name", ["metadata", "authors", "abstract", "bibtex", "batch"])
    async def test_falls_back_across_all_paper_tools(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec, tool_name: str
    ) -> None:
        calls = _serve(monkeypatch, spec, spec.transient_error, spec.work)

        if tool_name == "batch":
            entry = (await paper.get_papers_metadata([spec.identifier]))["papers"][0]
            assert entry["_input"] == spec.identifier
            assert entry["title"] == spec.work["title"]
        else:
            entry = await getattr(paper, f"get_paper_{tool_name}")(spec.identifier)
            if tool_name == "metadata":
                assert entry["title"] == spec.work["title"]
            elif tool_name == "authors":
                assert entry["authors"][0]["name"] == spec.expected_author
                assert entry["page_institutions"] == [spec.expected_institution]
            elif tool_name == "abstract":
                assert entry["abstract"] == spec.expected_abstract
            elif tool_name == "bibtex":
                assert spec.expected_bibtex_substr in entry["bibtex"]

        assert _oa_calls(calls) == [(spec.expected_doi, False)]
        assert entry["_source"] == "openalex"
        assert entry["_canonical_id"] == spec.identifier
        assert entry[spec.unavailable_flag] is True

    @pytest.mark.asyncio
    async def test_follow_published_does_not_chain_from_a_fallback(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        calls = _serve(monkeypatch, spec, spec.transient_error, spec.work)

        result = await paper.get_paper_metadata(spec.identifier, follow_published=True)

        assert _oa_calls(calls) == [(spec.expected_doi, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == spec.identifier
        assert result[spec.unavailable_flag] is True
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_a_served_preprint_record_carries_no_flag(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec
    ) -> None:
        calls = _serve(monkeypatch, spec, spec.native_record, spec.work)

        result = await paper.get_paper_metadata(spec.identifier)

        assert calls == []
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
        calls = _serve(monkeypatch, _ARXIV_SPEC, error, _ARXIV_WORK)

        result = await paper.get_paper_metadata(_ARXIV_ID)

        assert _oa_calls(calls) == [(_DATACITE_DOI, False)]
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
        calls = _serve(monkeypatch, _ARXIV_SPEC, _EDGE_403_ERROR, _ARXIV_WORK)

        result = await paper.get_paper_metadata(identifier)

        assert _oa_calls(calls) == [(expected_doi, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == expected_canonical
        assert result["arxiv_unavailable"] is True


class TestForceRefreshPropagation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_batch", [False, True], ids=["singleton", "batch"])
    async def test_propagates_force_refresh(
        self, monkeypatch: pytest.MonkeyPatch, is_batch: bool
    ) -> None:
        calls = _serve(monkeypatch, _ARXIV_SPEC, _EDGE_403_ERROR, _ARXIV_WORK)

        entry = (
            (await paper.get_papers_metadata([_ARXIV_ID], force_refresh=True))["papers"][0]
            if is_batch
            else await paper.get_paper_metadata(_ARXIV_ID, force_refresh=True)
        )

        assert _oa_calls(calls) == [(_DATACITE_DOI, True)]
        assert entry["arxiv_unavailable"] is True


class TestDoesNotFallBack:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    @pytest.mark.parametrize("kind", ["not_found", "backpressure", "quota", "unflagged"])
    @pytest.mark.parametrize("is_batch", [False, True], ids=["singleton", "batch"])
    async def test_non_upstream_transient_errors_stay_preprint_errors(
        self, monkeypatch: pytest.MonkeyPatch, spec: _PreprintSpec, kind: str, is_batch: bool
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
        calls = _serve(monkeypatch, spec, error, spec.work)

        entry = (
            (await paper.get_papers_metadata([spec.identifier]))["papers"][0]
            if is_batch
            else await paper.get_paper_metadata(spec.identifier)
        )

        assert calls == []
        assert entry["error"] == error["error"]
        assert "suggestion" in entry
        assert "openalex_fallback_retryable" not in entry


class TestOpenAlexAlsoFails:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("spec", _PREPRINTS)
    @pytest.mark.parametrize(
        ("oa_error", "expect_flag"),
        [
            pytest.param({"error": "OpenAlex 503", "retryable": True}, True, id="transient"),
            pytest.param({"error": "No work found", "not_found": True}, False, id="definitive"),
        ],
    )
    @pytest.mark.parametrize("tool_name", ["bibtex", "abstract", "batch"])
    async def test_double_failure_signals_whether_fallback_is_retryable(
        self,
        monkeypatch: pytest.MonkeyPatch,
        spec: _PreprintSpec,
        oa_error: dict[str, Any],
        expect_flag: bool,
        tool_name: str,
    ) -> None:
        _serve(monkeypatch, spec, spec.transient_error, oa_error)

        if tool_name == "batch":
            entry = (await paper.get_papers_metadata([spec.identifier]))["papers"][0]
            assert entry["_input"] == spec.identifier
        else:
            entry = await getattr(paper, f"get_paper_{tool_name}")(spec.identifier)

        assert entry["error"] == spec.transient_error["error"]
        if expect_flag:
            assert entry["retryable"] is True
            assert entry["openalex_fallback_retryable"] is True
        else:
            assert "openalex_fallback_retryable" not in entry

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
