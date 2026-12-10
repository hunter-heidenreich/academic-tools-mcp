"""Tests for ``get_paper_metadata(..., follow_published=True)`` in ``tools/paper.py``.

Covers bioRxiv and arXiv preprint-to-journal chaining and the three-state
``published_lookup_retryable`` verdict.
"""

from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from academic_tools_mcp import server
from academic_tools_mcp.net import http
from academic_tools_mcp.providers import arxiv, biorxiv, openalex
from tests.helpers.provider_fakes import (
    make_arxiv_paper,
    make_biorxiv_paper,
    make_openalex_work,
    stub_async,
    stub_async_fail,
)


@dataclass(frozen=True)
class _FollowSpec:
    source: str
    provider: Any
    identifier: str
    entry: dict[str, Any]
    unpublished_entry: dict[str, Any]
    published_doi: str
    preprint_key: str
    preprint_val: str


_BIORXIV_SPEC = _FollowSpec(
    source="biorxiv",
    provider=biorxiv,
    identifier="10.1101/2024.01.01.123",
    entry=make_biorxiv_paper(
        published_doi="10.1038/s41586-024-07000-0",
        pdf_url="https://example/pdf",
    ),
    unpublished_entry=make_biorxiv_paper(
        doi="10.1101/2024.01.01.123", title="Still preprint", published_doi=None
    ),
    published_doi="10.1038/s41586-024-07000-0",
    preprint_key="preprint_doi",
    preprint_val="10.1101/2024.01.01.123",
)

_ARXIV_ENTRY = make_arxiv_paper(
    id="http://arxiv.org/abs/hep-th/9901001v3",
    title="String Junctions (preprint)",
    doi="10.1143/PTP.101.1155",
    journal_ref="Prog.Theor.Phys.101:1155-1164,1999",
)

_ARXIV_SPEC = _FollowSpec(
    source="arxiv",
    provider=arxiv,
    identifier="hep-th/9901001",
    entry=_ARXIV_ENTRY,
    unpublished_entry={**_ARXIV_ENTRY, "doi": None},
    published_doi="10.1143/PTP.101.1155",
    preprint_key="preprint_arxiv_id",
    preprint_val="hep-th/9901001v3",
)

_SPECS = pytest.mark.parametrize("spec", [_BIORXIV_SPEC, _ARXIV_SPEC], ids=["biorxiv", "arxiv"])


class TestFollowPublished:
    """bioRxiv and arXiv preprints chain to OpenAlex when ``follow_published=True``."""

    @_SPECS
    @pytest.mark.asyncio
    async def test_default_off_never_calls_openalex(self, monkeypatch, spec: _FollowSpec):
        stub_async(monkeypatch, spec.provider, "get_paper", spec.entry)
        stub_async_fail(monkeypatch, openalex, "get_work", "must not call OpenAlex when False")

        result = await server.get_paper_metadata(spec.identifier)
        assert result["_source"] == spec.source
        assert "followed_published" not in result

    @_SPECS
    @pytest.mark.asyncio
    async def test_no_published_doi_returns_unmarked_preprint(self, monkeypatch, spec: _FollowSpec):
        stub_async(monkeypatch, spec.provider, "get_paper", spec.unpublished_entry)
        stub_async_fail(monkeypatch, openalex, "get_work", "must not call OpenAlex without DOI")

        result = await server.get_paper_metadata(spec.identifier, follow_published=True)
        assert result["_source"] == spec.source
        assert "followed_published" not in result

    @_SPECS
    @pytest.mark.asyncio
    async def test_chains_to_openalex_journal_record(self, monkeypatch, spec: _FollowSpec):
        stub_async(monkeypatch, spec.provider, "get_paper", spec.entry)
        calls = stub_async(
            monkeypatch,
            openalex,
            "get_work",
            make_openalex_work(
                title="Journal version title",
                doi=spec.published_doi.lower(),
                primary_location={"source": {"display_name": "Nature"}},
                open_access={
                    "is_oa": True,
                    "oa_status": "hybrid",
                    "oa_url": "https://nature.com/x",
                },
            ),
        )

        result = await server.get_paper_metadata(spec.identifier, follow_published=True)
        assert [args[0] for args, _ in calls] == [spec.published_doi]
        assert result["_source"] == f"openalex_via_{spec.source}"
        assert result["_canonical_id"] == spec.published_doi.lower()
        assert result["title"] == "Journal version title"
        assert result[spec.preprint_key] == spec.preprint_val
        assert result["followed_published"] is True

    @_SPECS
    @pytest.mark.parametrize(
        ("work_error", "retryable"),
        [
            ({"error": "No work found", "not_found": True}, False),
            ({"error": "OpenAlex server error (HTTP 503).", "retryable": True}, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_openalex_failure_falls_back_to_marked_preprint(
        self, monkeypatch, spec: _FollowSpec, work_error, retryable
    ):
        stub_async(monkeypatch, spec.provider, "get_paper", spec.entry)
        stub_async(monkeypatch, openalex, "get_work", work_error)

        result = await server.get_paper_metadata(spec.identifier, follow_published=True)
        assert result["_source"] == spec.source
        assert result["followed_published"] is False
        assert result.get("published_lookup_retryable", False) is retryable

    @pytest.mark.asyncio
    async def test_arxiv_follows_first_of_several_recorded_dois(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_paper",
            {**_ARXIV_ENTRY, "doi": "10.1143/PTP.101.1155 10.1143/PTP.101.9999"},
        )
        calls = stub_async(monkeypatch, openalex, "get_work", {"title": "String Junctions"})

        await server.get_paper_metadata("hep-th/9901001", follow_published=True)
        assert [args[0] for args, _ in calls] == ["10.1143/PTP.101.1155"]


class TestPublishedLookupRetryVerdict:
    """``published_lookup_retryable`` must appear for exactly the errors ``http`` marks retryable."""

    @pytest.mark.asyncio
    async def test_the_verdict_is_total_over_every_error_http_can_build(self, monkeypatch):
        stub_async(monkeypatch, biorxiv, "get_paper", _BIORXIV_SPEC.entry)
        request = httpx.Request("GET", "https://api.openalex.org/works/doi:10.1038/x")

        def status_error(code, headers=None):
            return httpx.HTTPStatusError(
                "boom",
                request=request,
                response=httpx.Response(code, request=request, headers=headers or {}),
            )

        produced = [
            http.not_found("gone"),
            http.parse_error_dict("OpenAlex"),
            http.error_dict(
                "OpenAlex", http.LocalBackpressureError("OpenAlex", pending=5, max_pending=5)
            ),
            http.error_dict("OpenAlex", status_error(429, {"Retry-After": "7"})),
            http.error_dict("OpenAlex", status_error(503)),
            http.error_dict("OpenAlex", status_error(418)),
            http.error_dict("OpenAlex", status_error(403)),
            http.error_dict("OpenAlex", httpx.TimeoutException("slow", request=request)),
            http.error_dict("OpenAlex", httpx.RequestError("dns", request=request)),
        ]

        for err in produced:
            stub_async(monkeypatch, openalex, "get_work", dict(err))
            result = await server.get_paper_metadata(
                _BIORXIV_SPEC.identifier, follow_published=True
            )
            assert result["followed_published"] is False
            tagged = result.get("published_lookup_retryable") is True
            assert tagged == (err.get("retryable") is True), err
