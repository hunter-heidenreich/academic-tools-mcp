"""HTML parsers and identifier helpers for NeurIPS (``proceedings.neurips.cc``)."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlsplit

from ..util import textnorm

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

_META_RE = re.compile(
    r'<meta\s+name="(citation_[^"]+)"\s+content="([^"]*)"',
    re.IGNORECASE,
)
_ABSTRACT_RE = re.compile(
    r'(?:<p\s+class="paper-abstract"[^>]*>|<h4>\s*Abstract\s*</h4>)\s*(.*?)(?:</section>|</div>|<h[234]\b)',
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")

_LI_RE = re.compile(r"<li[^>]*>(.*?)</li>", re.IGNORECASE | re.DOTALL)
_ITEM_LINK_RE = re.compile(
    r'<a[^>]*href="(/(?:paper_files/)?paper/(\d{4})/hash/([0-9a-f]{8,64})-[^"]+\.html)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_AUTHORS_RE = re.compile(
    r'(?:<span\s+class="paper-authors"[^>]*>|<i>)(.*?)(?:</span>|</i>)',
    re.IGNORECASE | re.DOTALL,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _clean_html(raw: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", raw)).split())


def norm_match_text(text: str) -> str:
    """Fold diacritics, lowercase, and collapse non-alphanumerics for fuzzy local search."""
    return _NON_ALNUM_RE.sub(" ", textnorm.fold(text).lower()).strip()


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


def _format_author_name(raw: str) -> str:
    """Flip ``'Last, First'`` citation_author strings to ``'First Last'`` when unambiguous."""
    if "," in raw:
        last, first = raw.split(",", 1)
        if first.strip() and last.strip():
            return f"{first.strip()} {last.strip()}"
    return raw.strip()


def parse_paper_page(
    page_html: str,
    canonical: str,
    *,
    page_url: str,
    bibtex: str | None = None,
) -> dict[str, Any] | None:
    """Parse a NeurIPS abstract page into a structured record, or ``None`` if not a paper page."""
    metas: dict[str, list[str]] = {}
    for match in _META_RE.finditer(page_html):
        key = match.group(1).lower()
        val = html.unescape(match.group(2)).strip()
        if val:
            metas.setdefault(key, []).append(val)

    title = metas.get("citation_title", [None])[0]
    if not title:
        return None

    year_str, paper_hash = canonical.split("/", 1)
    authors = [_format_author_name(a) for a in metas.get("citation_author", [])]
    first_page = metas.get("citation_firstpage", [None])[0]
    last_page = metas.get("citation_lastpage", [None])[0]
    pages = f"{first_page}-{last_page}" if first_page and last_page else first_page

    abstract: str | None = None
    if ab_match := _ABSTRACT_RE.search(page_html):
        cleaned = _clean_html(ab_match.group(1))
        abstract = cleaned or None

    pdf_url = metas.get("citation_pdf_url", [None])[0] or DEFAULT_PDF_URL.format(
        year=year_str, hash=paper_hash
    )
    venue = metas.get("citation_journal_title", [None])[0] or (
        "Advances in Neural Information Processing Systems"
    )

    return {
        "neurips_id": canonical,
        "title": title,
        "authors": [{"name": a} for a in authors],
        "abstract": abstract,
        "venue": venue,
        "volume": metas.get("citation_volume", [None])[0],
        "year": int(year_str),
        "publication_date": metas.get("citation_publication_date", [None])[0],
        "doi": metas.get("citation_doi", [None])[0],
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
        title = _clean_html(raw_title)
        authors: list[str] = []
        if auth_match := _AUTHORS_RE.search(block):
            authors = [a.strip() for a in _clean_html(auth_match.group(1)).split(",") if a.strip()]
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
