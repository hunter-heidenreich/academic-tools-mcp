"""Tests for OpenReview routing, BibTeX generation, and unified paper tools (Unit C)."""

from __future__ import annotations

import pytest

from academic_tools_mcp import bibtex, routing
from academic_tools_mcp.providers import openreview
from academic_tools_mcp.tools import paper, pipeline
from tests.helpers.provider_fakes import stub_async

_NOTE = {
    "openreview_id": "sGpCzsfd1K",
    "forum": "sGpCzsfd1K",
    "title": "ChartMimic: Evaluating LMM's Cross-Modal Reasoning Capability",
    "authors": ["Cheng Yang", "Chufan Shi", "Yaxin Liu"],
    "authorids": ["~Cheng_Yang1", "~Chufan_Shi1"],
    "abstract": "We introduce ChartMimic, a benchmark for chart-to-code generation.",
    "venue": "ICLR 2025 Poster",
    "venueid": "ICLR.cc/2025/Conference",
    "year": 2025,
    "url": "https://openreview.net/forum?id=sGpCzsfd1K",
    "has_pdf": True,
    "is_dblp": False,
    "bibtex": "@inproceedings{yang2025chartmimic,\n  title={ChartMimic},\n  year={2025}\n}",
}


class TestOpenReviewRouting:
    @pytest.mark.parametrize(
        "identifier",
        [
            "openreview:sGpCzsfd1K",
            "OPENREVIEW:sGpCzsfd1K",
            "https://openreview.net/forum?id=sGpCzsfd1K",
            "https://openreview.net/pdf?id=sGpCzsfd1K",
        ],
    )
    def test_routes_to_openreview_preserving_case(self, identifier):
        target = routing.resolve_target(identifier)
        assert target["namespace"] == "openreview"
        assert target["canonical"] == "sGpCzsfd1K"
        assert routing.resolve_metadata(identifier) == ("openreview", "sGpCzsfd1K")


class TestOpenReviewBibtex:
    def test_prefers_verbatim_bibtex(self):
        assert bibtex.generate_openreview_bibtex(_NOTE) == _NOTE["bibtex"]

    def test_synthesizes_inproceedings_when_verbatim_absent(self):
        note = {**_NOTE, "bibtex": None}
        entry = bibtex.generate_openreview_bibtex(note)
        assert entry.startswith("@inproceedings{yang2025chartmimic,")
        assert "booktitle={ICLR 2025 Poster}" in entry
        assert "year={2025}" in entry
        assert "url={https://openreview.net/forum?id=sGpCzsfd1K}" in entry

    def test_synthesizes_misc_when_venue_and_bibtex_absent(self):
        note = {**_NOTE, "bibtex": None, "venue": None}
        entry = bibtex.generate_openreview_bibtex(note)
        assert entry.startswith("@misc{")
        assert "booktitle=" not in entry


class TestOpenReviewUnifiedPaperTools:
    @pytest.mark.asyncio
    async def test_get_paper_metadata(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_note", _NOTE)

        result = await paper.get_paper_metadata("openreview:sGpCzsfd1K")

        assert result["_source"] == "openreview"
        assert result["_canonical_id"] == "sGpCzsfd1K"
        assert result["openreview_id"] == "sGpCzsfd1K"
        assert result["venue"] == "ICLR 2025 Poster"
        assert result["venueid"] == "ICLR.cc/2025/Conference"
        assert result["year"] == 2025
        assert result["has_pdf"] is True
        assert result["is_dblp"] is False

    @pytest.mark.asyncio
    async def test_get_paper_authors_pairs_authorids_and_pages(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_note", _NOTE)

        page1 = await paper.get_paper_authors("openreview:sGpCzsfd1K", page=1, page_size=2)
        page2 = await paper.get_paper_authors("openreview:sGpCzsfd1K", page=2, page_size=2)

        assert page1["_source"] == "openreview"
        assert page1["_canonical_id"] == "sGpCzsfd1K"
        assert page1["author_count"] == 3
        assert page1["has_more"] is True
        assert page1["authors"] == [
            {"name": "Cheng Yang", "openreview_id": "~Cheng_Yang1"},
            {"name": "Chufan Shi", "openreview_id": "~Chufan_Shi1"},
        ]
        assert page2["has_more"] is False
        assert page2["authors"] == [{"name": "Yaxin Liu", "openreview_id": None}]

    @pytest.mark.asyncio
    async def test_get_paper_abstract(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_note", _NOTE)

        result = await paper.get_paper_abstract("https://openreview.net/forum?id=sGpCzsfd1K")

        assert result == {
            "_source": "openreview",
            "_canonical_id": "sGpCzsfd1K",
            "title": _NOTE["title"],
            "abstract": _NOTE["abstract"],
        }

    @pytest.mark.asyncio
    async def test_get_paper_bibtex(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_note", _NOTE)

        result = await paper.get_paper_bibtex("openreview:sGpCzsfd1K")

        assert result == {
            "_source": "openreview",
            "_canonical_id": "sGpCzsfd1K",
            "bibtex": _NOTE["bibtex"],
        }

    @pytest.mark.asyncio
    async def test_get_papers_metadata_batch_handles_openreview(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_note", _NOTE)

        result = await paper.get_papers_metadata(["openreview:sGpCzsfd1K"])

        assert result["count"] == 1
        item = result["papers"][0]
        assert item["_input"] == "openreview:sGpCzsfd1K"
        assert item["_source"] == "openreview"
        assert item["_canonical_id"] == "sGpCzsfd1K"
        assert item["venue"] == "ICLR 2025 Poster"

    @pytest.mark.asyncio
    async def test_error_gets_openreview_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "get_note",
            {"error": "OpenReview: credentials not configured.", "retryable": False},
        )

        result = await paper.get_paper_metadata("openreview:sGpCzsfd1K")

        assert result["retryable"] is False
        assert "search_openreview" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_force_refresh_passes_through(self, monkeypatch):
        seen: list[bool] = []

        async def _stub(identifier: str, *, force_refresh: bool = False):
            seen.append(force_refresh)
            return _NOTE

        monkeypatch.setattr(openreview, "get_note", _stub)

        await paper.get_paper_metadata("openreview:sGpCzsfd1K", force_refresh=True)
        await paper.get_paper_authors("openreview:sGpCzsfd1K", force_refresh=True)
        await paper.get_paper_abstract("openreview:sGpCzsfd1K", force_refresh=True)
        await paper.get_paper_bibtex("openreview:sGpCzsfd1K", force_refresh=True)
        await paper.get_papers_metadata(["openreview:sGpCzsfd1K"], force_refresh=True)

        assert seen == [True, True, True, True, True]


class TestOpenReviewPipelineDownload:
    @pytest.mark.asyncio
    async def test_download_pdf_routes_to_openreview_and_strips_internal_path(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "download_pdf",
            {
                "openreview_id": "sGpCzsfd1K",
                "pdf_url": "https://openreview.net/pdf?id=sGpCzsfd1K",
                "path": "/tmp/internal/sGpCzsfd1K.pdf",
                "size_bytes": 1234,
                "cached": False,
            },
        )

        result = await pipeline.download_pdf("openreview:sGpCzsfd1K")

        assert result["openreview_id"] == "sGpCzsfd1K"
        assert result["size_bytes"] == 1234
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_download_pdf_enriches_openreview_error_with_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "download_pdf",
            {"error": "OpenReview: credentials not configured.", "retryable": False},
        )

        result = await pipeline.download_pdf("openreview:sGpCzsfd1K")

        assert result["retryable"] is False
        assert "import_paper" in result["suggestion"]


_FORUM_REVIEWS = {
    "openreview_id": "sGpCzsfd1K",
    "url": "https://openreview.net/forum?id=sGpCzsfd1K",
    "decision": "Accept (Poster)",
    "meta_review": "Solid benchmark.",
    "review_count": 1,
    "reviews": [
        {
            "review_id": "rev1",
            "date": "2024-11-07",
            "rating": 8,
            "confidence": 4,
            "soundness": 3,
            "presentation": 4,
            "contribution": 3,
            "summary": "Chart-to-code benchmark.",
            "strengths": "Well-curated.",
            "weaknesses": "Limited models.",
            "questions": "Human eval?",
        }
    ],
    "rebuttal_count": 1,
    "comment_count": 2,
}


class TestOpenReviewPaperReviewsTool:
    @pytest.mark.asyncio
    async def test_defaults_omit_prose_and_include_scores(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_forum_reviews", _FORUM_REVIEWS)

        result = await paper.get_paper_reviews("openreview:sGpCzsfd1K")

        assert result["_source"] == "openreview"
        assert result["_canonical_id"] == "sGpCzsfd1K"
        assert result["decision"] == "Accept (Poster)"
        assert result["has_meta_review"] is True
        assert "meta_review" not in result
        assert result["review_count"] == 1
        assert result["rebuttal_count"] == 1
        assert result["comment_count"] == 2
        rev = result["reviews"][0]
        assert rev["rating"] == 8
        assert "summary" not in rev
        assert "strengths" not in rev

    @pytest.mark.asyncio
    async def test_include_text_returns_meta_review_and_prose(self, monkeypatch):
        stub_async(monkeypatch, openreview, "get_forum_reviews", _FORUM_REVIEWS)

        result = await paper.get_paper_reviews("openreview:sGpCzsfd1K", include_text=True)

        assert result["meta_review"] == "Solid benchmark."
        assert result["reviews"][0]["summary"] == "Chart-to-code benchmark."
        assert result["reviews"][0]["weaknesses"] == "Limited models."

    @pytest.mark.asyncio
    async def test_non_openreview_identifier_refused_locally(self):
        result = await paper.get_paper_reviews("2301.00001")
        assert result["not_found"] is True
        assert "search_openreview" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_error_enriched_with_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openreview,
            "get_forum_reviews",
            {"error": "OpenReview: credentials not configured.", "retryable": False},
        )

        result = await paper.get_paper_reviews("openreview:sGpCzsfd1K")
        assert result["retryable"] is False
        assert "search_openreview" in result["suggestion"]
