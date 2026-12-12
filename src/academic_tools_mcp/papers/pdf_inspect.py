"""Local PDF inspection helpers: link annotations, layout-preserved page text, and page renders.

Requires the optional ``[fast]`` extra (``pymupdf``) for link extraction and page
rendering. ``extract_pdf_pages_text`` prefers ``pymupdf`` and falls back to the
system ``pdftotext -layout`` binary when ``pymupdf`` is absent.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

MAX_PAGE_SPAN = 10
MIN_RENDER_DPI = 72
MAX_RENDER_DPI = 300
DEFAULT_RENDER_DPI = 150
_ANCHOR_MAX_CHARS = 120

# Plain-text URL matcher for page-1 links printed without PDF /URI annotations.
_TEXT_URL_RE = re.compile(r"https?://[^\s<>()\[\]{}\"']+")
_TRAILING_PUNCT = ".,;:!?)>]}'\"`"

_CITATION_HOSTS = frozenset({"doi.org", "dx.doi.org", "www.doi.org"})
_ARXIV_HOSTS = frozenset({"arxiv.org", "www.arxiv.org", "export.arxiv.org"})


def _missing_pymupdf_error() -> dict[str, Any]:
    return {
        "error": "PyMuPDF (pymupdf) is not installed.",
        "retryable": False,
        "suggestion": "Install the optional [fast] extra: `uv sync --extra fast` or `pip install academic-tools-mcp[fast]`.",
    }


def _is_citation_url(url: str) -> bool:
    """Whether *url* is a DOI resolver or arXiv abstract/PDF citation link."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in _CITATION_HOSTS:
        return True
    return host in _ARXIV_HOSTS and parts.path.startswith(("/abs/", "/pdf/"))


def _clean_text_url(raw: str) -> str:
    return raw.rstrip(_TRAILING_PUNCT)


def extract_pdf_links(
    pdf_path: Path,
    *,
    include_citations: bool = False,
    include_page1_text_urls: bool = True,
) -> dict[str, Any]:
    """Extract deduplicated HTTP(S) ``/URI`` link annotations (plus optional page-1 text URLs)."""
    try:
        import pymupdf
    except ImportError:
        return _missing_pymupdf_error()

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 — pymupdf raises custom RuntimeError/FileDataError
        return {"error": f"Could not open PDF: {exc}", "retryable": False}

    links: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    filtered_citation_count = 0

    try:
        page_count = len(doc)
        for page_index in range(page_count):
            page = doc[page_index]
            page_num = page_index + 1

            for link in page.get_links():
                uri = link.get("uri")
                if not isinstance(uri, str):
                    continue
                url = uri.strip()
                if not url.startswith(("http://", "https://")):
                    continue
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                if not include_citations and _is_citation_url(url):
                    filtered_citation_count += 1
                    continue
                anchor: str | None = None
                rect = link.get("from")
                if rect is not None:
                    raw_anchor = " ".join(page.get_textbox(rect).split())
                    if raw_anchor:
                        anchor = raw_anchor[:_ANCHOR_MAX_CHARS]
                links.append(
                    {
                        "url": url,
                        "page": page_num,
                        "source": "annotation",
                        "anchor": anchor,
                    }
                )

            if include_page1_text_urls and page_num == 1:
                page1_text = page.get_text("text", sort=True)
                for match in _TEXT_URL_RE.finditer(page1_text):
                    url = _clean_text_url(match.group(0))
                    if not url.startswith(("http://", "https://")) or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    if not include_citations and _is_citation_url(url):
                        filtered_citation_count += 1
                        continue
                    links.append(
                        {
                            "url": url,
                            "page": 1,
                            "source": "page1_text",
                            "anchor": None,
                        }
                    )
    finally:
        doc.close()

    return {
        "page_count": page_count,
        "link_count": len(links),
        "filtered_citation_count": filtered_citation_count,
        "links": links,
    }


def _pdftotext_pages(
    pdf_path: Path, start_page: int, end_page: int, max_chars: int
) -> dict[str, Any]:
    binary = shutil.which("pdftotext")
    if binary is None:
        return _missing_pymupdf_error()

    proc = subprocess.run(  # noqa: S603 — fixed argv, no shell
        [binary, "-f", str(start_page), "-l", str(end_page), "-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        return {
            "error": f"pdftotext failed (exit {proc.returncode}): {proc.stderr.strip()}",
            "retryable": False,
        }
    text = proc.stdout
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return {
        "page_count": None,
        "start_page": start_page,
        "end_page": end_page,
        "char_count": len(text),
        "truncated": truncated,
        "text": text,
    }


def extract_pdf_pages_text(
    pdf_path: Path,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    max_chars: int = 32000,
) -> dict[str, Any]:
    """Extract layout-preserved text for ``start_page..end_page`` (1-based, inclusive)."""
    target_end = start_page if end_page is None else end_page
    if start_page < 1 or target_end < start_page:
        return {
            "error": f"Invalid page range: {start_page}..{target_end}.",
            "retryable": False,
        }
    if target_end - start_page + 1 > MAX_PAGE_SPAN:
        return {
            "error": f"Page span exceeds max of {MAX_PAGE_SPAN} pages per call.",
            "retryable": False,
        }

    try:
        import pymupdf
    except ImportError:
        return _pdftotext_pages(pdf_path, start_page, target_end, max_chars)

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Could not open PDF: {exc}", "retryable": False}

    try:
        page_count = len(doc)
        if start_page > page_count:
            return {
                "error": f"start_page ({start_page}) exceeds PDF page count ({page_count}).",
                "retryable": False,
            }
        actual_end = min(target_end, page_count)
        chunks = [
            f"--- Page {p} ---\n{doc[p - 1].get_text('text', sort=True).strip()}"
            for p in range(start_page, actual_end + 1)
        ]
    finally:
        doc.close()

    text = "\n\n".join(chunks)
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return {
        "page_count": page_count,
        "start_page": start_page,
        "end_page": actual_end,
        "char_count": len(text),
        "truncated": truncated,
        "text": text,
    }


def render_pdf_page(
    pdf_path: Path,
    *,
    page: int = 1,
    dpi: int = DEFAULT_RENDER_DPI,
) -> tuple[bytes, int, int, int] | dict[str, Any]:
    """Render one 1-based PDF page to PNG bytes, returning ``(png, page_count, width, height)``."""
    if page < 1:
        return {"error": f"Invalid page number: {page}.", "retryable": False}
    if dpi < MIN_RENDER_DPI or dpi > MAX_RENDER_DPI:
        return {
            "error": f"DPI must be between {MIN_RENDER_DPI} and {MAX_RENDER_DPI} (got {dpi}).",
            "retryable": False,
        }

    try:
        import pymupdf
    except ImportError:
        return _missing_pymupdf_error()

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Could not open PDF: {exc}", "retryable": False}

    try:
        page_count = len(doc)
        if page > page_count:
            return {
                "error": f"page ({page}) exceeds PDF page count ({page_count}).",
                "retryable": False,
            }
        pix = doc[page - 1].get_pixmap(dpi=dpi)
        return bytes(pix.tobytes("png")), page_count, int(pix.width), int(pix.height)
    finally:
        doc.close()
