"""Tests for pipeline/metadata polish: prefer_pdf, raw_affiliations, latexml links, ChemRxiv /v1."""

from __future__ import annotations

import httpx
import pytest

from academic_tools_mcp import papers, routing
from academic_tools_mcp.papers import latexml
from academic_tools_mcp.providers import arxiv, openalex
from academic_tools_mcp.tools import formatting, pipeline
from tests.helpers.json_transport import Resp, stub_json_responses


class TestLatexmlExternalLinks:
    def test_preserves_external_links_and_keeps_internal_anchors_plain(self):
        html = """<article class="ltx_document">
        <h1 class="ltx_title ltx_title_document">Demo</h1>
        <p>Code is <a href="https://github.com/org/repo">here</a>,
        bare <a href="https://example.org/x">https://example.org/x</a>,
        and see <a href="#S2">Section 2</a>.</p>
        </article>"""
        md = latexml.to_markdown(html)
        assert "[here](https://github.com/org/repo)" in md
        assert "https://example.org/x" in md
        assert "[https://example.org/x]" not in md
        assert "Section 2" in md and "#S2" not in md


class TestRawAffiliations:
    def test_openalex_and_crossref_authors_include_raw_affiliations(self):
        oa_work = {
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A1", "display_name": "Jane Doe"},
                    "author_position": "first",
                    "is_corresponding": True,
                    "institutions": [{"display_name": "Prometheus Biosciences"}],
                    "raw_affiliation_strings": ["Promontory Labs, San Francisco"],
                }
            ]
        }
        oa = formatting.format_openalex_authors(oa_work, 0, 10)
        assert oa["authors"][0]["institutions"] == ["Prometheus Biosciences"]
        assert oa["authors"][0]["raw_affiliations"] == ["Promontory Labs, San Francisco"]

        cr_work = {
            "author": [
                {
                    "given": "Jane",
                    "family": "Doe",
                    "sequence": "first",
                    "affiliation": [{"name": "Promontory Labs, San Francisco"}],
                }
            ]
        }
        cr = formatting.format_crossref_authors(cr_work, 0, 10)
        assert cr["authors"][0]["raw_affiliations"] == ["Promontory Labs, San Francisco"]


class TestChemrxivDoiToggle:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("input_doi", "expected_alt"),
        [
            ("10.26434/chemrxiv.15000288", "10.26434/chemrxiv.15000288/v1"),
            ("10.26434/chemrxiv.11439984/v1", "10.26434/chemrxiv.11439984"),
        ],
    )
    async def test_toggles_v1_suffix_on_definitive_404(self, monkeypatch, input_doi, expected_alt):
        seen: list[httpx.Request] = stub_json_responses(
            monkeypatch,
            Resp(404, {"error": "not found"}),
            Resp(200, {"id": "https://openalex.org/W99", "title": "ChemRxiv Paper"}),
            provider=openalex,
        )

        result = await openalex.get_work(input_doi)
        assert result["id"] == "https://openalex.org/W99"
        assert len(seen) == 2
        assert expected_alt in str(seen[1].url)


class TestConvertPaperPreferPdf:
    @pytest.mark.asyncio
    async def test_prefer_pdf_skips_arxiv_html_and_converts_pdf(self, monkeypatch):
        target = routing.resolve_target("2301.00001")
        target["pdf_path"].parent.mkdir(parents=True, exist_ok=True)
        target["pdf_path"].write_bytes(b"%PDF-1.4\n%%EOF\n")

        async def _fail_html(*args, **kwargs):
            raise AssertionError("HTML path must not be called when prefer_pdf=True")

        monkeypatch.setattr(arxiv, "get_html", _fail_html)
        monkeypatch.setattr(papers, "recorded_conversion_mode", lambda _ns, _cid: "html")

        captured: dict = {}

        async def _fake_convert_pdf(pdf, ns, cid, *, force_refresh=False, mode="full"):
            captured["force_refresh"] = force_refresh
            captured["mode"] = mode
            return {
                "sections": [{"index": 0, "title": "Intro", "approx_tokens": 10}],
                "total_approx_tokens": 10,
                "sections_detected": True,
                "cached": False,
                "conversion_mode": mode,
            }

        monkeypatch.setattr(papers, "convert_pdf", _fake_convert_pdf)

        result = await pipeline.convert_paper("2301.00001", prefer_pdf=True)
        assert result["conversion_mode"] == "full"
        assert captured["force_refresh"] is True
