"""Unit and tool tests for ``papers/pdf_inspect.py`` and local PDF inspection tools."""

from __future__ import annotations

import concurrent.futures
import subprocess
import sys
from pathlib import Path

import pymupdf
import pytest
from fastmcp.utilities.types import Image

from academic_tools_mcp import routing
from academic_tools_mcp.papers import pdf_inspect
from academic_tools_mcp.tools import pipeline

# Minimal PDF with a corrupt TrueType /FontFile2 stream that triggers a real
# `MuPDF error: library error: FT_New_Memory_Face(BrokenFont): unknown file format`
# diagnostic on unsilenced PyMuPDF while still extracting text cleanly.
_BROKEN_FONT_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
    b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >> endobj\n"
    b"4 0 obj << /Type /Font /Subtype /TrueType /BaseFont /BrokenFont /FontDescriptor 5 0 R >> endobj\n"
    b"5 0 obj << /Type /FontDescriptor /FontName /BrokenFont /Flags 32 /FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile2 7 0 R >> endobj\n"
    b"6 0 obj << /Length 48 >> stream\nBT /F1 12 Tf 72 720 Td (Hello broken font) Tj ET\nendstream endobj\n"
    b"7 0 obj << /Length 16 >> stream\nNOT_A_VALID_FONT\nendstream endobj\n"
    b"trailer << /Root 1 0 R >>\n%%EOF\n"
)


def _build_sample_pdf(path: Path) -> Path:
    """Create a 2-page PDF with /URI annotations, a plain-text page-1 URL, and citation links."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()

    p1 = doc.new_page()
    p1.insert_text((72, 72), "Sample Paper Title\nCode: https://github.com/example/plain-url.")
    # Clickable GitHub annotation on page 1
    rect_gh = pymupdf.Rect(72, 110, 260, 130)
    p1.insert_text((72, 125), "Official Repo")
    p1.insert_link(
        {"kind": pymupdf.LINK_URI, "from": rect_gh, "uri": "https://github.com/example/repo"}
    )
    # Citation links (should be filtered by default)
    rect_doi = pymupdf.Rect(72, 140, 260, 160)
    p1.insert_text((72, 155), "DOI link")
    p1.insert_link({"kind": pymupdf.LINK_URI, "from": rect_doi, "uri": "https://doi.org/10.1000/x"})
    rect_arxiv = pymupdf.Rect(72, 170, 260, 190)
    p1.insert_text((72, 185), "arXiv ref")
    p1.insert_link(
        {"kind": pymupdf.LINK_URI, "from": rect_arxiv, "uri": "https://arxiv.org/abs/2301.00001"}
    )

    p2 = doc.new_page()
    p2.insert_text((72, 72), "Section 2: Experiments\nFootnote: Trained on 8 A100 GPUs.")
    # Duplicate GitHub annotation + new HF dataset link on page 2
    p2.insert_link(
        {"kind": pymupdf.LINK_URI, "from": rect_gh, "uri": "https://github.com/example/repo"}
    )
    rect_hf = pymupdf.Rect(72, 110, 300, 130)
    p2.insert_text((72, 125), "HuggingFace Dataset")
    p2.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": rect_hf,
            "uri": "https://huggingface.co/datasets/example/bench",
        }
    )

    doc.save(path)
    doc.close()
    return path


class TestExtractPdfLinks:
    def test_extracts_annotations_and_page1_text_filtering_citations(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        result = pdf_inspect.extract_pdf_links(pdf)

        assert result["page_count"] == 2
        assert result["filtered_citation_count"] == 2
        urls = [row["url"] for row in result["links"]]
        assert urls == [
            "https://github.com/example/repo",
            "https://github.com/example/plain-url",
            "https://huggingface.co/datasets/example/bench",
        ]
        assert result["links"][0]["source"] == "annotation"
        assert result["links"][0]["page"] == 1
        assert result["links"][0]["anchor"] == "Official Repo"
        assert result["links"][1]["source"] == "page1_text"
        assert result["links"][2]["page"] == 2

    def test_include_citations_keeps_doi_and_arxiv(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        result = pdf_inspect.extract_pdf_links(
            pdf, include_citations=True, include_page1_text_urls=False
        )
        assert result["filtered_citation_count"] == 0
        urls = [row["url"] for row in result["links"]]
        assert "https://doi.org/10.1000/x" in urls
        assert "https://arxiv.org/abs/2301.00001" in urls
        assert "https://github.com/example/plain-url" not in urls

    def test_corrupt_pdf_returns_error(self, tmp_path):
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"not a pdf")
        result = pdf_inspect.extract_pdf_links(bad)
        assert "error" in result and result["retryable"] is False


class TestExtractPdfPagesText:
    def test_extracts_page_slice_with_layout(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        p1 = pdf_inspect.extract_pdf_pages_text(pdf, start_page=1)
        assert p1["page_count"] == 2
        assert p1["start_page"] == 1 and p1["end_page"] == 1
        assert "Sample Paper Title" in p1["text"]
        assert "Section 2" not in p1["text"]

        both = pdf_inspect.extract_pdf_pages_text(pdf, start_page=1, end_page=2)
        assert both["end_page"] == 2
        assert "Sample Paper Title" in both["text"]
        assert "8 A100 GPUs" in both["text"]

    def test_truncates_at_max_chars(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        result = pdf_inspect.extract_pdf_pages_text(pdf, start_page=1, max_chars=15)
        assert result["truncated"] is True
        assert result["char_count"] == 15

    def test_invalid_range_and_out_of_bounds_errors(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        assert "error" in pdf_inspect.extract_pdf_pages_text(pdf, start_page=5)
        assert "error" in pdf_inspect.extract_pdf_pages_text(pdf, start_page=2, end_page=1)
        assert "error" in pdf_inspect.extract_pdf_pages_text(pdf, start_page=1, end_page=20)


class TestRenderPdfPage:
    def test_renders_valid_png(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        rendered = pdf_inspect.render_pdf_page(pdf, page=1, dpi=96)
        assert isinstance(rendered, tuple)
        png, page_count, width, height = rendered
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert page_count == 2
        assert width > 0 and height > 0

    def test_out_of_bounds_page_and_dpi_return_error(self, tmp_path):
        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        assert isinstance(pdf_inspect.render_pdf_page(pdf, page=9), dict)
        assert isinstance(pdf_inspect.render_pdf_page(pdf, page=1, dpi=50), dict)
        assert isinstance(pdf_inspect.render_pdf_page(pdf, page=1, dpi=600), dict)


class TestPipelineInspectionTools:
    @pytest.mark.asyncio
    async def test_uncached_pdf_returns_not_cached_error(self):
        for tool in (
            pipeline.get_paper_links,
            pipeline.get_paper_page_text,
            pipeline.render_paper_page,
        ):
            res = await tool("2301.00001")
            assert isinstance(res, dict) and "error" in res
            assert "suggestion" in res

    @pytest.mark.asyncio
    async def test_all_three_tools_work_on_cached_pdf(self):
        target = routing.resolve_target("2301.00001")
        _build_sample_pdf(target["pdf_path"])

        links = await pipeline.get_paper_links("2301.00001")
        assert links["paper_identifier"] == "2301.00001"
        assert links["link_count"] == 3
        assert "path" not in links

        page_text = await pipeline.get_paper_page_text("2301.00001", start_page=2)
        assert page_text["paper_identifier"] == "2301.00001"
        assert "8 A100 GPUs" in page_text["text"]

        img = await pipeline.render_paper_page("2301.00001", page=1, dpi=96)
        assert isinstance(img, Image)
        assert img.data is not None and img.data.startswith(b"\x89PNG\r\n\x1a\n")


class TestFallbacksAndErrors:
    def test_missing_pymupdf_error_and_pdftotext_fallback(self, tmp_path, monkeypatch):
        import builtins

        pdf = _build_sample_pdf(tmp_path / "sample.pdf")
        real_import = builtins.__import__

        def _block_pymupdf(name, *args, **kwargs):
            if name == "pymupdf":
                raise ImportError("no pymupdf")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _block_pymupdf)

        links_err = pdf_inspect.extract_pdf_links(pdf)
        assert "pymupdf" in links_err["error"].lower()
        assert links_err["retryable"] is False

        render_err = pdf_inspect.render_pdf_page(pdf, page=1)
        assert isinstance(render_err, dict) and "pymupdf" in render_err["error"].lower()

        # Without pdftotext too, extract_pdf_pages_text returns the missing-pymupdf error.
        monkeypatch.setattr(pdf_inspect.shutil, "which", lambda _cmd: None)
        text_err = pdf_inspect.extract_pdf_pages_text(pdf, start_page=1)
        assert "pymupdf" in text_err["error"].lower()


class TestStdoutIsolationAndConcurrency:
    def test_mupdf_font_error_does_not_leak_to_stdout_in_fresh_process(self, tmp_path):
        pdf = tmp_path / "broken_font.pdf"
        pdf.write_bytes(_BROKEN_FONT_PDF)

        script = (
            "from pathlib import Path\n"
            "from academic_tools_mcp.papers import pdf_inspect\n"
            f"p = Path({str(pdf)!r})\n"
            "res = pdf_inspect.extract_pdf_pages_text(p, start_page=1, end_page=1)\n"
            "assert 'Hello broken font' in res['text'], res\n"
            "links = pdf_inspect.extract_pdf_links(p)\n"
            "assert 'error' not in links, links\n"
            "rendered = pdf_inspect.render_pdf_page(p, page=1, dpi=72)\n"
            "assert isinstance(rendered, tuple), rendered\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == ""

    def test_resilences_even_if_pymupdf_display_errors_reenabled(self, tmp_path, capsys):
        pdf = tmp_path / "broken_font.pdf"
        pdf.write_bytes(_BROKEN_FONT_PDF)

        pymupdf.TOOLS.mupdf_display_errors(True)
        pymupdf.set_messages(stream=sys.stdout)

        result = pdf_inspect.extract_pdf_pages_text(pdf, start_page=1, end_page=1)
        assert "Hello broken font" in result["text"]
        assert capsys.readouterr().out == ""
        assert pymupdf.TOOLS.mupdf_warnings(reset=False) == ""

    def test_concurrent_pdf_inspect_calls_emit_nothing_to_stdout(self, tmp_path, capsys):
        pdf = tmp_path / "broken_font.pdf"
        pdf.write_bytes(_BROKEN_FONT_PDF)

        def _run(idx: int):
            if idx % 3 == 0:
                return pdf_inspect.extract_pdf_pages_text(pdf, start_page=1, end_page=1)
            if idx % 3 == 1:
                return pdf_inspect.extract_pdf_links(pdf)
            return pdf_inspect.render_pdf_page(pdf, page=1, dpi=72)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_run, range(12)))

        for res in results:
            if isinstance(res, dict):
                assert "error" not in res, res
            else:
                assert isinstance(res, tuple) and res[0].startswith(b"\x89PNG\r\n\x1a\n")
        assert capsys.readouterr().out == ""
