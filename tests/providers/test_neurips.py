"""Unit and integration tests for NeurIPS (``providers/neurips.py`` and tools)."""

from __future__ import annotations

import httpx
import pytest

from academic_tools_mcp import bibtex, corpus, routing
from academic_tools_mcp.providers import neurips
from academic_tools_mcp.tools import paper, pipeline, search
from tests.helpers.json_transport import stub_transport
from tests.helpers.provider_fakes import stub_async

_HASH = "000f947dcaff8fbffcc3f53a1314f358"
_CID = f"2024/{_HASH}"

_ABS_HTML = f"""<!doctype html><html><head>
<meta name="citation_title" content="MicroAdam: Accurate Adaptive Optimization">
<meta name="citation_author" content="Modoranu, Ionut-Vlad">
<meta name="citation_author" content="Alistarh, Dan">
<meta name="citation_journal_title" content="Advances in Neural Information Processing Systems">
<meta name="citation_volume" content="37">
<meta name="citation_doi" content="10.52202/079017-0001">
<meta name="citation_firstpage" content="1">
<meta name="citation_lastpage" content="43">
<meta name="citation_pdf_url" content="https://proceedings.neurips.cc/paper_files/paper/2024/file/{_HASH}-Paper-Conference.pdf">
<meta name="citation_publication_date" content="2024-12-16">
</head><body>
<h2 class="section-label">Abstract</h2>
<p class="paper-abstract"><p>We propose MicroAdam for low-memory optimization.</p></p>
</section></body></html>"""

_BIB_TEXT = """@inproceedings{NEURIPS2024_000f947d,
 author = {Modoranu, Ionut-Vlad and Alistarh, Dan},
 booktitle = {Advances in Neural Information Processing Systems},
 doi = {10.52202/079017-0001},
 pages = {1--43},
 title = {MicroAdam: Accurate Adaptive Optimization},
 volume = {37},
 year = {2024}
}"""

_YEAR_HTML = f"""<html><body><ul>
<li class="conference"><div class="paper-content">
  <a title="paper title" href="/paper_files/paper/2024/hash/{_HASH}-Abstract-Conference.html">MicroAdam: Accurate Adaptive Optimization</a>
  <span class="paper-authors">Ionut-Vlad Modoranu, Dan Alistarh</span>
</div></li>
<li class="conference"><div class="paper-content">
  <a title="paper title" href="/paper_files/paper/2024/hash/005413e90d003d13886019607b037f52-Abstract-Conference.html">Fair Wasserstein Coresets</a>
  <span class="paper-authors">Zikai Xiong</span>
</div></li>
</ul></body></html>"""


class TestNeuripsIdentifiersAndParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (f"neurips:{_CID}", _CID),
            (f"NEURIPS:2024/{_HASH.upper()}", _CID),
            (
                f"https://proceedings.neurips.cc/paper_files/paper/2024/hash/{_HASH}-Abstract-Conference.html",
                _CID,
            ),
            (
                f"https://proceedings.neurips.cc/paper_files/paper/2024/file/{_HASH}-Paper-Conference.pdf",
                _CID,
            ),
            (
                f"https://papers.nips.cc/paper/2024/hash/{_HASH}-Abstract.html",
                _CID,
            ),
        ],
    )
    def test_valid_spellings(self, raw, expected):
        assert neurips.is_neurips_id(raw) is True
        assert neurips.canonical_key(raw) == expected
        assert routing.resolve_metadata(raw) == ("neurips", expected)

    @pytest.mark.parametrize("raw", ["", _CID, "https://example.com/paper/2024/hash/abc"])
    def test_invalid_or_bare_rejected(self, raw):
        assert neurips.is_neurips_id(raw) is False

    def test_restore_slashes_in_corpus(self):
        assert corpus._restore_slashes(neurips.NAMESPACE, f"2024_{_HASH}") == _CID

    def test_parse_paper_page_and_bibtex(self):
        parsed = neurips.parse_paper_page(
            _ABS_HTML, _CID, page_url="https://proceedings.neurips.cc/...", bibtex=_BIB_TEXT
        )
        assert parsed is not None
        assert parsed["title"] == "MicroAdam: Accurate Adaptive Optimization"
        assert parsed["authors"] == [{"name": "Ionut-Vlad Modoranu"}, {"name": "Dan Alistarh"}]
        assert parsed["volume"] == "37"
        assert parsed["pages"] == "1-43"
        assert parsed["doi"] == "10.52202/079017-0001"
        assert "low-memory optimization" in parsed["abstract"]
        assert bibtex.generate_neurips_bibtex(parsed) == _BIB_TEXT

        fallback = bibtex.generate_neurips_bibtex({**parsed, "bibtex": None})
        assert fallback.startswith("@inproceedings{modoranu2024microadam,")
        assert "pages={1--43}" in fallback


class TestNeuripsProvider:
    @pytest.mark.asyncio
    async def test_get_paper_fetches_abstract_and_bibtex_and_caches(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("-Abstract-Conference.html"):
                return httpx.Response(200, text=_ABS_HTML)
            if request.url.path.endswith("-Bibtex.bib"):
                return httpx.Response(200, text=_BIB_TEXT)
            return httpx.Response(404)

        seen = stub_transport(monkeypatch, handler, provider=neurips)

        first = await neurips.get_paper(f"neurips:{_CID}")
        second = await neurips.get_paper(
            f"https://proceedings.neurips.cc/paper_files/paper/2024/hash/{_HASH}-Abstract-Conference.html"
        )
        assert first["title"] == "MicroAdam: Accurate Adaptive Optimization"
        assert first["bibtex"] == _BIB_TEXT
        assert second == first
        assert len(seen) == 2  # 1 abstract + 1 bibtex

    @pytest.mark.asyncio
    async def test_get_paper_404_negative_cached(self, monkeypatch):
        seen = stub_transport(monkeypatch, lambda _r: httpx.Response(404), provider=neurips)
        r1 = await neurips.get_paper("neurips:2024/deadbeef0000")
        r2 = await neurips.get_paper("neurips:2024/deadbeef0000")
        assert r1["not_found"] is True and r2["not_found"] is True
        assert len(seen) == 3  # 3 abstract templates tried once; 0 on second call

    @pytest.mark.asyncio
    async def test_search_papers_caches_year_index(self, monkeypatch):
        seen = stub_transport(
            monkeypatch, lambda _r: httpx.Response(200, text=_YEAR_HTML), provider=neurips
        )

        r1 = await neurips.search_papers("MicroAdam", year=2024)
        r2 = await neurips.search_papers("Wasserstein", year=2024)
        assert r1["total_results"] == 1
        assert r1["papers"][0]["neurips_id"] == _CID
        assert r2["total_results"] == 1
        assert len(seen) == 1

    @pytest.mark.asyncio
    async def test_download_pdf_streams_and_caches(self, monkeypatch):
        pdf_bytes = b"%PDF-1.4\n%%EOF\n"
        seen = stub_transport(
            monkeypatch,
            lambda _r: httpx.Response(
                200, headers={"content-type": "application/pdf"}, content=pdf_bytes
            ),
            provider=neurips,
        )
        first = await neurips.download_pdf(f"neurips:{_CID}")
        second = await neurips.download_pdf(f"neurips:{_CID}")
        assert first["cached"] is False
        assert second["cached"] is True
        assert len(seen) == 1


class TestNeuripsTools:
    @pytest.mark.asyncio
    async def test_unified_paper_tools_search_and_download(self, monkeypatch):
        parsed = neurips.parse_paper_page(
            _ABS_HTML, _CID, page_url="https://proceedings.neurips.cc/...", bibtex=_BIB_TEXT
        )
        assert parsed is not None
        stub_async(monkeypatch, neurips, "get_paper", parsed)

        meta = await paper.get_paper_metadata(f"neurips:{_CID}")
        assert meta["_source"] == "neurips"
        assert meta["volume"] == "37"

        authors = await paper.get_paper_authors(f"neurips:{_CID}")
        assert authors["author_count"] == 2

        ab = await paper.get_paper_abstract(f"neurips:{_CID}")
        assert "low-memory" in ab["abstract"]

        bib = await paper.get_paper_bibtex(f"neurips:{_CID}")
        assert bib["bibtex"] == _BIB_TEXT

        batch = await paper.get_papers_metadata([f"neurips:{_CID}"])
        assert batch["papers"][0]["_source"] == "neurips"

        stub_async(
            monkeypatch,
            neurips,
            "search_papers",
            {
                "year": 2024,
                "total_results": 1,
                "papers": [
                    {
                        "neurips_id": _CID,
                        "title": "MicroAdam: Accurate Adaptive Optimization",
                        "authors": ["Ionut-Vlad Modoranu", "Dan Alistarh"],
                        "url": f"https://proceedings.neurips.cc/paper_files/paper/2024/hash/{_HASH}-Abstract-Conference.html",
                    }
                ],
            },
        )
        sr = await search.search_neurips("MicroAdam", year=2024)
        assert sr["year"] == 2024
        assert sr["results"][0]["neurips_id"] == _CID

        stub_async(
            monkeypatch,
            neurips,
            "download_pdf",
            {"neurips_id": _CID, "path": "/tmp/x.pdf", "size_bytes": 100, "cached": False},
        )
        dl = await pipeline.download_pdf(f"neurips:{_CID}")
        assert dl["neurips_id"] == _CID
        assert "path" not in dl
