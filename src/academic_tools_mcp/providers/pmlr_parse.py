"""HTML parsers and identifier helpers for PMLR (``proceedings.mlr.press``)."""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlsplit

from ..util import textnorm

BASE_URL = "https://proceedings.mlr.press"
PAPER_URL = "https://proceedings.mlr.press/{}.html"
DEFAULT_PDF_URL = "https://proceedings.mlr.press/{vol}/{slug}/{slug}.pdf"

_PREFIX_RE = re.compile(r"^pmlr:v?(\d+)/([A-Za-z0-9][A-Za-z0-9._-]{0,80})$", re.IGNORECASE)
_URL_PATH_RE = re.compile(
    r"^/v(\d+)/([A-Za-z0-9][A-Za-z0-9._-]{0,80})(?:\.html|/[A-Za-z0-9._-]+\.pdf)?/?$",
    re.IGNORECASE,
)
_PMLR_HOSTS = frozenset({"proceedings.mlr.press", "www.proceedings.mlr.press"})
_VOL_RE = re.compile(r"^v?(\d+)$", re.IGNORECASE)

_META_RE = re.compile(
    r'<meta\s+name="(citation_[^"]+)"\s+content="([^"]*)"',
    re.IGNORECASE,
)
_ABSTRACT_RE = re.compile(r'<div[^>]*id="abstract"[^>]*>(.*?)</div>', re.IGNORECASE | re.DOTALL)
_BIBTEX_RE = re.compile(r'<code[^>]*id="bibtex"[^>]*>(.*?)</code>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")

_PAPER_DIV_RE = re.compile(r'<div\s+class="paper">(.*?)</div>', re.IGNORECASE | re.DOTALL)
_TITLE_P_RE = re.compile(r'<p\s+class="title">(.*?)</p>', re.IGNORECASE | re.DOTALL)
_AUTHORS_SPAN_RE = re.compile(r'<span\s+class="authors">(.*?)</span>', re.IGNORECASE | re.DOTALL)
_ABS_HREF_RE = re.compile(
    r'href="(?:https?://proceedings\.mlr\.press)?/?(v\d+/[A-Za-z0-9._-]+)\.html"',
    re.IGNORECASE,
)
_PDF_HREF_RE = re.compile(r'href="(https?://[^"]+\.pdf)"', re.IGNORECASE)
_VOLUME_LI_RE = re.compile(
    r'<li[^>]*>\s*<a\s+href="(?:https?://proceedings\.mlr\.press/)?/?(v\d+)/?"[^>]*>.*?</a>(.*?)</li>',
    re.IGNORECASE | re.DOTALL,
)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Common ML conference acronyms mapped to substrings in PMLR's volume titles.
VENUE_ALIASES: dict[str, str] = {
    "icml": "international conference on machine learning",
    "aistats": "artificial intelligence and statistics",
    "colt": "conference on learning theory",
    "corl": "conference on robot learning",
    "chil": "conference on health, inference, and learning",
    "uai": "uncertainty in artificial intelligence",
    "alt": "algorithmic learning theory",
    "acml": "asian conference on machine learning",
    "midl": "medical imaging with deep learning",
    "l4dc": "learning for dynamics and control",
}


def _clean_html(raw: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", raw)).split())


def norm_match_text(text: str) -> str:
    """Fold diacritics, lowercase, and collapse non-alphanumerics for fuzzy local search."""
    return _NON_ALNUM_RE.sub(" ", textnorm.fold(text).lower()).strip()


def normalize_volume(volume: str) -> str | None:
    """Normalize ``'235'`` or ``'v235'`` to ``'v235'``, or ``None`` if invalid."""
    match = _VOL_RE.match(volume.strip())
    return f"v{match.group(1)}" if match else None


def extract_pmlr_id(identifier: str) -> str | None:
    """Extract canonical ``'v<num>/<slug>'`` from ``pmlr:...`` or a PMLR URL, or ``None``."""
    text = identifier.strip()
    if not text:
        return None
    if match := _PREFIX_RE.match(text):
        vol, slug = match.group(1), match.group(2).lower().removesuffix(".html")
        return f"v{vol}/{slug}"

    if "proceedings.mlr.press" not in text.lower():
        return None
    url = text if "://" in text else f"https://{text}"
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in _PMLR_HOSTS:
        return None
    if match := _URL_PATH_RE.match(parts.path):
        slug = match.group(2).lower().removesuffix(".html")
        return f"v{match.group(1)}/{slug}"
    return None


def is_pmlr_id(identifier: str) -> bool:
    """Whether *identifier* is a recognized ``pmlr:`` ID or ``proceedings.mlr.press`` URL."""
    return extract_pmlr_id(identifier) is not None


def canonical_key(identifier: str) -> str:
    """Return canonical ``'v<num>/<slug>'`` for *identifier*."""
    extracted = extract_pmlr_id(identifier)
    return extracted if extracted is not None else identifier.strip().lower()


def default_pdf_url(canonical: str) -> str:
    """Return the standard PMLR PDF URL for a canonical ``'v<num>/<slug>'`` ID."""
    vol, slug = canonical.split("/", 1)
    return DEFAULT_PDF_URL.format(vol=vol, slug=slug)


def parse_paper_page(page_html: str, canonical: str) -> dict[str, Any] | None:
    """Parse a PMLR paper HTML page into a structured record, or ``None`` if not a paper page."""
    metas: dict[str, list[str]] = {}
    for match in _META_RE.finditer(page_html):
        key = match.group(1).lower()
        val = html.unescape(match.group(2)).strip()
        if val:
            metas.setdefault(key, []).append(val)

    title = metas.get("citation_title", [None])[0]
    if not title:
        return None

    authors = metas.get("citation_author", [])
    pub_date = metas.get("citation_publication_date", [None])[0]
    year: int | None = None
    if pub_date and (ym := _YEAR_RE.search(pub_date)):
        year = int(ym.group(1))

    first_page = metas.get("citation_firstpage", [None])[0]
    last_page = metas.get("citation_lastpage", [None])[0]
    pages = f"{first_page}-{last_page}" if first_page and last_page else first_page

    abstract: str | None = None
    if ab_match := _ABSTRACT_RE.search(page_html):
        cleaned = _clean_html(ab_match.group(1))
        abstract = cleaned or None

    bibtex: str | None = None
    if bib_match := _BIBTEX_RE.search(page_html):
        raw_bib = html.unescape(bib_match.group(1)).strip()
        bibtex = raw_bib or None

    vol = canonical.split("/", 1)[0]
    pdf_url = metas.get("citation_pdf_url", [None])[0] or default_pdf_url(canonical)
    venue = (
        metas.get("citation_conference_title", [None])[0]
        or metas.get("citation_inbook_title", [None])[0]
    )

    return {
        "pmlr_id": canonical,
        "volume": vol,
        "title": title,
        "authors": [{"name": a} for a in authors],
        "abstract": abstract,
        "venue": venue,
        "year": year,
        "publication_date": pub_date,
        "pages": pages,
        "issn": metas.get("citation_issn", [None])[0],
        "url": metas.get("citation_abstract_html_url", [None])[0] or PAPER_URL.format(canonical),
        "pdf_url": pdf_url,
        "bibtex": bibtex,
    }


def parse_volume_papers(page_html: str) -> list[dict[str, Any]]:
    """Parse every ``<div class="paper">`` entry from a PMLR volume index page."""
    entries: list[dict[str, Any]] = []
    for block_match in _PAPER_DIV_RE.finditer(page_html):
        block = block_match.group(1)
        id_match = _ABS_HREF_RE.search(block)
        title_match = _TITLE_P_RE.search(block)
        if not id_match or not title_match:
            continue
        pmlr_id = id_match.group(1).lower()
        title = _clean_html(title_match.group(1))
        authors: list[str] = []
        if auth_match := _AUTHORS_SPAN_RE.search(block):
            raw_authors = _clean_html(auth_match.group(1))
            authors = [a.strip() for a in raw_authors.split(",") if a.strip()]
        pdf_match = _PDF_HREF_RE.search(block)
        entries.append(
            {
                "pmlr_id": pmlr_id,
                "title": title,
                "authors": authors,
                "url": PAPER_URL.format(pmlr_id),
                "pdf_url": pdf_match.group(1) if pdf_match else default_pdf_url(pmlr_id),
            }
        )
    return entries


def parse_volume_catalog(page_html: str) -> list[dict[str, Any]]:
    """Parse volume entries from ``https://proceedings.mlr.press/``."""
    volumes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for match in _VOLUME_LI_RE.finditer(page_html):
        vol = match.group(1).lower()
        if vol in seen:
            continue
        seen.add(vol)
        desc = _clean_html(match.group(2))
        year = int(ym.group(1)) if (ym := _YEAR_RE.search(desc)) else None
        volumes.append({"volume": vol, "title": desc, "year": year})
    return volumes
