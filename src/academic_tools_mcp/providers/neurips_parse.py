"""HTML parsers and identifier helpers for NeurIPS (``proceedings.neurips.cc``)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ..util import textnorm
from . import proceedings

BASE_URL = "https://proceedings.neurips.cc"
YEAR_INDEX_URL = "https://proceedings.neurips.cc/paper_files/paper/{year}"
ABSTRACT_URL_TEMPLATES = (
    "https://proceedings.neurips.cc/paper_files/paper/{year}/hash/{hash}-Abstract-Conference.html",
    "https://proceedings.neurips.cc/paper_files/paper/{year}/hash/{hash}-Abstract.html",
    "https://proceedings.neurips.cc/paper_files/paper/{year}/hash/{hash}-Abstract-Datasets_and_Benchmarks_Track.html",
)
BIBTEX_URL = "https://proceedings.neurips.cc/paper_files/paper/{year}/file/{hash}-Bibtex.bib"
DEFAULT_PDF_URL = (
    "https://proceedings.neurips.cc/paper_files/paper/{year}/file/{hash}-Paper-Conference.pdf"
)

_PREFIX_RE = re.compile(r"^neurips:(\d{4})/([0-9a-f]{8,64})$", re.IGNORECASE)
_URL_PATH_RE = re.compile(
    r"^/(?:paper_files/)?paper/(\d{4})/(?:hash|file)/([0-9a-f]{8,64})-[A-Za-z0-9_-]+\.(?:html|pdf|bib)$",
    re.IGNORECASE,
)
_NEURIPS_HOSTS = frozenset(
    {
        "proceedings.neurips.cc",
        "papers.nips.cc",
        "papers.neurips.cc",
        "proceedings.nips.cc",
    }
)

_ABSTRACT_RE = re.compile(
    r'(?:<p\s+class="paper-abstract"[^>]*>|<h4>\s*Abstract\s*</h4>)\s*(.*?)(?:</section>|</div>|<h[234]\b)',
    re.IGNORECASE | re.DOTALL,
)

_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_ITEM_LINK_RE = re.compile(
    r'<a[^>]*href="(/(?:paper_files/)?paper/(\d{4})/hash/([0-9a-f]{8,64})-[^"]+\.html)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_AUTHORS_RE = re.compile(
    r'(?:<span\s+class="paper-authors"[^>]*>|<i>)(.*?)(?:</span>|</i>)',
    re.IGNORECASE | re.DOTALL,
)
norm_match_text = textnorm.fold_alnum


def extract_neurips_id(identifier: str) -> str | None:
    """Extract canonical ``'<year>/<hash>'`` from ``neurips:...`` or a NeurIPS URL, or ``None``."""
    text = identifier.strip()
    if not text:
        return None
    if match := _PREFIX_RE.match(text):
        return f"{match.group(1)}/{match.group(2).lower()}"

    low = text.lower()
    if "neurips.cc" not in low and "nips.cc" not in low:
        return None
    url = text if "://" in text else f"https://{text}"
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in _NEURIPS_HOSTS:
        return None
    if match := _URL_PATH_RE.match(parts.path):
        return f"{match.group(1)}/{match.group(2).lower()}"
    return None


def is_neurips_id(identifier: str) -> bool:
    """Whether *identifier* is a recognized ``neurips:`` ID or ``proceedings.neurips.cc`` URL."""
    return extract_neurips_id(identifier) is not None


def canonical_key(identifier: str) -> str:
    """Return canonical ``'<year>/<hash>'`` for *identifier*."""
    extracted = extract_neurips_id(identifier)
    return extracted if extracted is not None else identifier.strip().lower()


def parse_paper_page(
    page_html: str,
    canonical: str,
    *,
    page_url: str,
    bibtex: str | None = None,
) -> dict[str, Any] | None:
    """Parse a NeurIPS abstract page into a structured record, or ``None`` if not a paper page."""
    metas = proceedings.parse_citation_metas(page_html)
    title = proceedings.first_meta(metas, "citation_title")
    if not title:
        return None

    year_str, paper_hash = canonical.split("/", 1)
    authors = [textnorm.flip_author_name(a) for a in metas.get("citation_author", [])]
    pages = proceedings.page_range(metas)

    abstract: str | None = None
    if ab_match := _ABSTRACT_RE.search(page_html):
        cleaned = textnorm.strip_markup(ab_match.group(1))
        abstract = cleaned or None

    pdf_url = proceedings.first_meta(metas, "citation_pdf_url") or DEFAULT_PDF_URL.format(
        year=year_str, hash=paper_hash
    )
    venue = proceedings.first_meta(metas, "citation_journal_title") or (
        "Advances in Neural Information Processing Systems"
    )

    return {
        "neurips_id": canonical,
        "title": title,
        "authors": [{"name": a} for a in authors],
        "abstract": abstract,
        "venue": venue,
        "volume": proceedings.first_meta(metas, "citation_volume"),
        "year": int(year_str),
        "publication_date": proceedings.first_meta(metas, "citation_publication_date"),
        "doi": proceedings.first_meta(metas, "citation_doi"),
        "pages": pages,
        "url": page_url,
        "pdf_url": pdf_url,
        "bibtex": bibtex.strip() if isinstance(bibtex, str) and bibtex.strip() else None,
    }


def parse_year_index(page_html: str) -> list[dict[str, Any]]:
    """Parse every paper listing from a NeurIPS annual proceedings index page."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for li_match in _LI_RE.finditer(page_html):
        block = li_match.group(1)
        link_match = _ITEM_LINK_RE.search(block)
        if not link_match:
            continue
        href, year_str, paper_hash, raw_title = link_match.groups()
        neurips_id = f"{year_str}/{paper_hash.lower()}"
        if neurips_id in seen:
            continue
        seen.add(neurips_id)
        title = textnorm.strip_markup(raw_title)
        authors: list[str] = []
        if auth_match := _AUTHORS_RE.search(block):
            authors = [
                a.strip()
                for a in textnorm.strip_markup(auth_match.group(1)).split(",")
                if a.strip()
            ]
        entries.append(
            {
                "neurips_id": neurips_id,
                "title": title,
                "authors": authors,
                "year": int(year_str),
                "url": f"{BASE_URL}{href}",
            }
        )
    return entries
