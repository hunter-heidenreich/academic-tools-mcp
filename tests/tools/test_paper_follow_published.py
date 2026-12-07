"""Tests for ``get_paper_metadata(..., follow_published=True)`` in ``tools/paper.py``.

Covers bioRxiv and arXiv preprint-to-journal chaining and the three-state
``published_lookup_retryable`` verdict.
"""

from typing import ClassVar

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
)


class TestFollowPublished:
    """When follow_published=True and a bioRxiv preprint has been
    formally published, get_paper_metadata should automatically chain
    to OpenAlex for the journal version. Without follow_published the
    bioRxiv record is returned unchanged.
    """

    @pytest.mark.asyncio
    async def test_default_returns_biorxiv_record(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                version="1",
                type="new results",
                category="neuroscience",
                license="cc_by",
                published_doi="10.1038/s41586-024-07000-0",
                pdf_url="https://www.biorxiv.org/content/10.1101/2024.01.01.123v1.full.pdf",
            ),
        )

        async def _no_openalex(doi, **kwargs):
            raise AssertionError("OpenAlex must NOT be called when follow_published is False")

        monkeypatch.setattr(openalex, "get_work", _no_openalex)

        result = await server.get_paper_metadata("10.1101/2024.01.01.123")
        assert result["_source"] == "biorxiv"
        assert result["title"] == "Preprint title"
        assert result["published_doi"] == "10.1038/s41586-024-07000-0"
        # No chain requested → the followed_published signal must stay absent
        # so the default response shape is unchanged.
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_follow_published_returns_openalex_journal_record(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                published_doi="10.1038/s41586-024-07000-0",
                pdf_url="https://example/pdf",
            ),
        )

        async def fake_openalex_get_work(doi, **kwargs):
            assert doi == "10.1038/s41586-024-07000-0", (
                "follow_published must call OpenAlex with the published_doi, not the preprint DOI"
            )
            return make_openalex_work(
                title="Journal version title",
                doi=doi,
                publication_year=2024,
                publication_date="2024-03-15",
                language="en",
                primary_location={"source": {"display_name": "Nature"}},
                open_access={
                    "is_oa": True,
                    "oa_status": "hybrid",
                    "oa_url": "https://nature.com/x",
                },
            )

        monkeypatch.setattr(openalex, "get_work", fake_openalex_get_work)

        result = await server.get_paper_metadata("10.1101/2024.01.01.123", follow_published=True)
        assert result["_source"] == "openalex_via_biorxiv"
        assert result["title"] == "Journal version title"
        assert result["doi"] == "10.1038/s41586-024-07000-0"
        assert result["venue"] == "Nature"
        assert result["is_oa"] is True
        # The chain must remain visible — agents that want to know
        # the original preprint can find it here.
        assert result["preprint_doi"] == "10.1101/2024.01.01.123"
        # The chain succeeded: signal it explicitly.
        assert result["followed_published"] is True

    @pytest.mark.asyncio
    async def test_follow_published_no_published_doi_returns_preprint(self, monkeypatch):
        # An unpublished preprint: follow_published=True must still
        # return the bioRxiv record (no journal version exists). The
        # parameter is opt-in convenience, not "I refuse to return a
        # preprint".
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(doi="10.1101/unpub", title="Still preprint", published_doi=None),
        )

        async def _no_openalex(doi, **kwargs):
            raise AssertionError("OpenAlex must NOT be called when there is no published_doi")

        monkeypatch.setattr(openalex, "get_work", _no_openalex)

        result = await server.get_paper_metadata("10.1101/unpub", follow_published=True)
        assert result["_source"] == "biorxiv"
        assert result["title"] == "Still preprint"
        # No journal version to follow → no chain attempted → the signal is
        # absent (the null published_doi already tells the story).
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_follow_published_falls_back_when_openalex_misses(self, monkeypatch):
        # Journal version exists but isn't in OpenAlex yet (paper too
        # new to index, etc.). OpenAlex returns a *definitive* 404
        # (not_found=True). We must fall back to the preprint record
        # so the agent gets *something* — silently failing or erroring
        # would surprise the agent and force a retry path.
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                doi="10.1101/2024.fresh",
                title="Fresh preprint",
                published_doi="10.1038/not-yet-indexed",
                pdf_url="https://example/pdf",
            ),
        )
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {"error": "No work found for DOI: 10.1038/not-yet-indexed", "not_found": True},
        )

        result = await server.get_paper_metadata("10.1101/2024.fresh", follow_published=True)
        assert result["_source"] == "biorxiv"
        assert result["title"] == "Fresh preprint"
        assert result["published_doi"] == "10.1038/not-yet-indexed"
        # A chain was attempted and OpenAlex missed — the agent must be able
        # to tell this is preprint-era metadata for a *published* paper, not
        # one that simply has no journal version yet.
        assert result["followed_published"] is False
        # A definitive 404 ("not indexed yet") must NOT be tagged as
        # retryable — retrying won't conjure a record that isn't there.
        assert "published_lookup_retryable" not in result

    @pytest.mark.asyncio
    async def test_follow_published_transient_openalex_error_is_flagged(self, monkeypatch):
        # The journal version may well be in OpenAlex, but the lookup hit a
        # transient failure (5xx / timeout / garbled body) — error dict has
        # no not_found. We still fall back to the preprint so the agent gets
        # *something*, but tag published_lookup_retryable so it can tell this
        # apart from a definitive "not indexed yet" miss and retry.
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                doi="10.1101/2024.transient",
                title="Transient preprint",
                published_doi="10.1038/maybe-indexed",
                pdf_url="https://example/pdf",
            ),
        )
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {"error": "OpenAlex server error (HTTP 503). Transient — retry.", "retryable": True},
        )

        result = await server.get_paper_metadata("10.1101/2024.transient", follow_published=True)
        assert result["_source"] == "biorxiv"
        assert result["title"] == "Transient preprint"
        assert result["followed_published"] is False
        # The distinguishing signal: a retry might surface the journal record.
        assert result["published_lookup_retryable"] is True


class TestPublishedLookupRetryVerdict:
    """`published_lookup_retryable` is a claim that retrying the chain might
    work. `http`'s vocabulary is three-state — transient carries
    `retryable: True`, a definitive miss carries `not_found: True`, and any
    other 4xx carries neither, deliberately ("unknown != definitive"). Reading
    the tag off the *absence* of `not_found` collapses three states into two
    and sends the agent back at a call that can never succeed.
    """

    @staticmethod
    def _chain(monkeypatch, work_error):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            make_biorxiv_paper(
                title="Preprint",
                published_doi="10.1038/s41586-024-07000-0",
            ),
        )
        stub_async(monkeypatch, openalex, "get_work", work_error)
        return server.get_paper_metadata("10.1101/2024.01.01.123", follow_published=True)

    @pytest.mark.asyncio
    async def test_an_unclassified_4xx_is_not_reported_as_retryable(self, monkeypatch):
        request = httpx.Request("GET", "https://api.openalex.org/works/doi:10.1038/x")
        err = http.error_dict(
            "OpenAlex",
            httpx.HTTPStatusError(
                "boom",
                request=request,
                response=httpx.Response(403, request=request, content=b"forbidden"),
            ),
        )
        assert "retryable" not in err and "not_found" not in err, "the premise of this test"

        result = await self._chain(monkeypatch, err)
        assert result["_source"] == "biorxiv"
        assert result["followed_published"] is False
        assert "published_lookup_retryable" not in result

    @pytest.mark.asyncio
    async def test_a_transient_failure_is_reported_as_retryable(self, monkeypatch):
        result = await self._chain(monkeypatch, {"error": "OpenAlex 503", "retryable": True})
        assert result["published_lookup_retryable"] is True

    @pytest.mark.asyncio
    async def test_a_definitive_miss_is_not_reported_as_retryable(self, monkeypatch):
        result = await self._chain(monkeypatch, {"error": "No work found", "not_found": True})
        assert result["followed_published"] is False
        assert "published_lookup_retryable" not in result

    @pytest.mark.asyncio
    async def test_the_verdict_is_total_over_every_error_http_can_build(self, monkeypatch):
        """The coupling between `http`'s constructors and this one branch.

        Nothing else links them, so a new classification key — or a change to
        which errors carry `retryable` — would silently re-flavour the tag.
        The tag must appear for exactly the errors `http` calls retryable.
        """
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
            result = await self._chain(monkeypatch, dict(err))
            assert result["followed_published"] is False
            tagged = result.get("published_lookup_retryable") is True
            assert tagged == (err.get("retryable") is True), err


class TestFollowPublishedArxiv:
    _ENTRY: ClassVar[dict] = make_arxiv_paper(
        id="http://arxiv.org/abs/hep-th/9901001v3",
        title="String Junctions (preprint)",
        doi="10.1143/PTP.101.1155",
        journal_ref="Prog.Theor.Phys.101:1155-1164,1999",
    )

    def _serve(self, monkeypatch, entry, work):
        stub_async(monkeypatch, arxiv, "get_paper", entry)
        return stub_async(monkeypatch, openalex, "get_work", work)

    @pytest.mark.asyncio
    async def test_a_recorded_doi_chains_to_the_journal_record(self, monkeypatch):
        calls = self._serve(
            monkeypatch,
            self._ENTRY,
            make_openalex_work(title="String Junctions", doi="10.1143/ptp.101.1155"),
        )

        result = await server.get_paper_metadata("hep-th/9901001", follow_published=True)

        assert [args[0] for args, _ in calls] == ["10.1143/PTP.101.1155"]
        assert result["_source"] == "openalex_via_arxiv"
        assert result["_canonical_id"] == "10.1143/ptp.101.1155"
        assert result["title"] == "String Junctions"
        assert result["preprint_arxiv_id"] == "hep-th/9901001v3"
        assert result["followed_published"] is True

    @pytest.mark.asyncio
    async def test_without_follow_published_openalex_is_never_asked(self, monkeypatch):
        calls = self._serve(monkeypatch, self._ENTRY, {"title": "unused"})

        result = await server.get_paper_metadata("hep-th/9901001")

        assert calls == []
        assert result["_source"] == "arxiv"
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_no_recorded_doi_returns_the_preprint_unmarked(self, monkeypatch):
        calls = self._serve(monkeypatch, {**self._ENTRY, "doi": None}, {"title": "unused"})

        result = await server.get_paper_metadata("hep-th/9901001", follow_published=True)

        assert calls == []
        assert result["_source"] == "arxiv"
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_the_first_of_several_recorded_dois_is_followed(self, monkeypatch):
        calls = self._serve(
            monkeypatch,
            {**self._ENTRY, "doi": "10.1143/PTP.101.1155 10.1143/PTP.101.9999"},
            {"title": "String Junctions"},
        )

        await server.get_paper_metadata("hep-th/9901001", follow_published=True)

        assert [args[0] for args, _ in calls] == ["10.1143/PTP.101.1155"]

    @pytest.mark.parametrize(
        ("work", "retryable"),
        [
            ({"error": "No work found", "not_found": True}, False),
            ({"error": "OpenAlex server error (HTTP 503).", "retryable": True}, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_openalex_miss_falls_back_to_the_marked_preprint(
        self, monkeypatch, work, retryable
    ):
        self._serve(monkeypatch, self._ENTRY, work)

        result = await server.get_paper_metadata("hep-th/9901001", follow_published=True)

        assert result["_source"] == "arxiv"
        assert result["title"] == "String Junctions (preprint)"
        assert result["followed_published"] is False
        assert result.get("published_lookup_retryable", False) is retryable
