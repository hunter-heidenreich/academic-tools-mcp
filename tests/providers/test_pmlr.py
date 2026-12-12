"""Unit and integration tests for PMLR (``providers/pmlr.py`` and tools)."""

from __future__ import annotations

import httpx
import pytest

from academic_tools_mcp import bibtex, corpus, routing
from academic_tools_mcp.providers import pmlr
from academic_tools_mcp.tools import paper, pipeline, search
from tests.helpers.json_transport import Resp, stub_text_responses, stub_transport
from tests.helpers.provider_fakes import stub_async

_PAPER_HTML = """<!DOCTYPE html><html><head>
<meta name="citation_title" content="Position: The Platonic Representation Hypothesis">
<meta name="citation_author" content="Minyoung Huh">
<meta name="citation_author" content="Brian Cheung">
<meta name="citation_publication_date" content="2024/07/08">
<meta name="citation_firstpage" content="20617">
<meta name="citation_lastpage" content="20642">
<meta name="citation_conference_title" content="International Conference on Machine Learning">
<meta name="citation_issn" content="2640-3498">
<meta name="citation_abstract_html_url" content="https://proceedings.mlr.press/v235/huh24a.html">
<meta name="citation_pdf_url" content="https://raw.githubusercontent.com/mlresearch/v235/main/assets/huh24a/huh24a.pdf">
</head><body>
<div id="abstract">We argue that representations in AI models are converging.</div>
<code id="bibtex">@InProceedings{pmlr-v235-huh24a,
  title = {Position: The Platonic Representation Hypothesis},
  year = {2024}
}</code>
</body></html>"""

_VOLUME_HTML = """<html><body>
<div class="paper">
  <p class="title">Position: The Platonic Representation Hypothesis</p>
  <p class="details"><span class="authors">Minyoung Huh,&nbsp;Brian Cheung</span></p>
  <p class="links">
    [<a href="https://proceedings.mlr.press/v235/huh24a.html">abs</a>]
    [<a href="https://raw.githubusercontent.com/mlresearch/v235/main/assets/huh24a/huh24a.pdf">Download PDF</a>]
  </p>
</div>
<div class="paper">
  <p class="title">Another Paper on Diffusion</p>
  <p class="details"><span class="authors">Jane Doe</span></p>
  <p class="links">[<a href="https://proceedings.mlr.press/v235/doe24a.html">abs</a>]</p>
</div>
</body></html>"""

_CATALOG_HTML = """<html><body><ul>
<li><a href="v235">Volume 235</a> Proceedings of the 41st International Conference on Machine Learning, 2024</li>
<li><a href="v238">Volume 238</a> Proceedings of The 27th International Conference on Artificial Intelligence and Statistics, 2024</li>
</ul></body></html>"""


class TestPmlrIdentifiersAndParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("pmlr:v235/huh24a", "v235/huh24a"),
            ("PMLR:235/Huh24a", "v235/huh24a"),
            ("https://proceedings.mlr.press/v235/huh24a.html", "v235/huh24a"),
            ("https://proceedings.mlr.press/v235/huh24a/huh24a.pdf", "v235/huh24a"),
        ],
    )
    def test_valid_spellings(self, raw, expected):
        assert pmlr.is_pmlr_id(raw) is True
        assert pmlr.canonical_key(raw) == expected
        assert routing.resolve_metadata(raw) == ("pmlr", expected)

    @pytest.mark.parametrize("raw", ["", "v235/huh24a", "https://example.com/v235/huh24a.html"])
    def test_invalid_or_bare_rejected(self, raw):
        assert pmlr.is_pmlr_id(raw) is False

    def test_restore_slashes_in_corpus(self):
        assert corpus._restore_slashes(pmlr.NAMESPACE, "v235_huh24a") == "v235/huh24a"

    def test_parse_paper_page(self):
        parsed = pmlr.parse_paper_page(_PAPER_HTML, "v235/huh24a")
        assert parsed is not None
        assert parsed["pmlr_id"] == "v235/huh24a"
        assert parsed["title"] == "Position: The Platonic Representation Hypothesis"
        assert parsed["authors"] == [{"name": "Minyoung Huh"}, {"name": "Brian Cheung"}]
        assert parsed["year"] == 2024
        assert parsed["pages"] == "20617-20642"
        assert parsed["abstract"] == "We argue that representations in AI models are converging."
        assert parsed["bibtex"].startswith("@InProceedings{pmlr-v235-huh24a,")

    def test_bibtex_verbatim_and_fallback(self):
        parsed = pmlr.parse_paper_page(_PAPER_HTML, "v235/huh24a")
        assert parsed is not None
        assert bibtex.generate_pmlr_bibtex(parsed) == parsed["bibtex"]
        fallback = bibtex.generate_pmlr_bibtex({**parsed, "bibtex": None})
        assert fallback.startswith("@inproceedings{huh2024position,")
        assert "pages={20617--20642}" in fallback


class TestPmlrProvider:
    @pytest.mark.asyncio
    async def test_get_paper_fetches_and_caches(self, monkeypatch):
        seen = stub_text_responses(monkeypatch, Resp(200, _PAPER_HTML), provider=pmlr)

        first = await pmlr.get_paper("pmlr:v235/huh24a")
        second = await pmlr.get_paper("https://proceedings.mlr.press/v235/huh24a.html")
        assert first["title"] == "Position: The Platonic Representation Hypothesis"
        assert second == first
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_get_paper_404_negative_cached(self, monkeypatch):
        seen = stub_text_responses(monkeypatch, Resp(404, "not found"), provider=pmlr)
        r1 = await pmlr.get_paper("pmlr:v235/missing99z")
        r2 = await pmlr.get_paper("pmlr:v235/missing99z")
        assert r1["not_found"] is True and r2["not_found"] is True
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_search_papers_resolves_venue_and_year_and_caches_volume(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/":
                return httpx.Response(200, text=_CATALOG_HTML)
            if request.url.path == "/v235/":
                return httpx.Response(200, text=_VOLUME_HTML)
            raise AssertionError(f"unexpected: {request.url}")

        seen = stub_transport(monkeypatch, handler, provider=pmlr)

        r1 = await pmlr.search_papers("Platonic Representation", venue="ICML", year=2024)
        r2 = await pmlr.search_papers("Diffusion", volume="235")

        assert r1["volume"] == "v235"
        assert r1["total_results"] == 1
        assert r1["papers"][0]["pmlr_id"] == "v235/huh24a"
        assert r2["total_results"] == 1
        assert r2["papers"][0]["pmlr_id"] == "v235/doe24a"
        assert len(seen) == 2  # 1 catalog + 1 volume fetch reused by second search

    @pytest.mark.asyncio
    async def test_download_pdf_streams_and_caches(self, monkeypatch):
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"
        seen = stub_transport(
            monkeypatch,
            lambda _r: httpx.Response(
                200, headers={"content-type": "application/pdf"}, content=pdf_bytes
            ),
            provider=pmlr,
        )

        first = await pmlr.download_pdf("pmlr:v235/huh24a")
        second = await pmlr.download_pdf("pmlr:v235/huh24a")
        assert first["cached"] is False
        assert first["pmlr_id"] == "v235/huh24a"
        assert second["cached"] is True
        assert len(seen) == 1


class TestPmlrTools:
    @pytest.mark.asyncio
    async def test_unified_paper_tools_and_search_and_download(self, monkeypatch):
        parsed = pmlr.parse_paper_page(_PAPER_HTML, "v235/huh24a")
        assert parsed is not None
        stub_async(monkeypatch, pmlr, "get_paper", parsed)

        meta = await paper.get_paper_metadata("pmlr:v235/huh24a")
        assert meta["_source"] == "pmlr"
        assert meta["pages"] == "20617-20642"

        authors = await paper.get_paper_authors("pmlr:v235/huh24a")
        assert authors["author_count"] == 2

        ab = await paper.get_paper_abstract("pmlr:v235/huh24a")
        assert "converging" in ab["abstract"]

        bib = await paper.get_paper_bibtex("pmlr:v235/huh24a")
        assert bib["bibtex"].startswith("@InProceedings{pmlr-v235-huh24a,")

        batch = await paper.get_papers_metadata(["pmlr:v235/huh24a"])
        assert batch["papers"][0]["_source"] == "pmlr"

        stub_async(
            monkeypatch,
            pmlr,
            "search_papers",
            {
                "volume": "v235",
                "total_results": 1,
                "papers": [
                    {
                        "pmlr_id": "v235/huh24a",
                        "title": "Position: The Platonic Representation Hypothesis",
                        "authors": ["Minyoung Huh", "Brian Cheung"],
                        "url": "https://proceedings.mlr.press/v235/huh24a.html",
                        "pdf_url": "https://proceedings.mlr.press/v235/huh24a/huh24a.pdf",
                    }
                ],
            },
        )
        sr = await search.search_pmlr("Platonic", volume="v235")
        assert sr["volume"] == "v235"
        assert sr["results"][0]["pmlr_id"] == "v235/huh24a"

        stub_async(
            monkeypatch,
            pmlr,
            "download_pdf",
            {"pmlr_id": "v235/huh24a", "path": "/tmp/x.pdf", "size_bytes": 100, "cached": False},
        )
        dl = await pipeline.download_pdf("pmlr:v235/huh24a")
        assert dl["pmlr_id"] == "v235/huh24a"
        assert "path" not in dl
