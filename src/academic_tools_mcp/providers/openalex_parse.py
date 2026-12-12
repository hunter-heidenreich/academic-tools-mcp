"""Pure identifier normalization, URL safety, and response-parsing helpers for OpenAlex."""

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from ..net import http
from ..util import doinorm, orcidnorm
from ..util.jsonshape import as_dict, non_empty_str, non_neg_int as _non_neg_int

canonical_doi = doinorm.canonical


def _usable_http_url(value: Any) -> str | None:
    """Return a stripped ``http(s)`` URL with a valid public host and port, or None."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if http.is_public_http_url(candidate) else None


def best_pdf_url(work: dict[str, Any]) -> str | None:
    """Pick the best public HTTP(S) open-access PDF URL from a raw OpenAlex work, or None.

    Checks ``best_oa_location.pdf_url``, ``primary_location.pdf_url``, then
    ``open_access.oa_url``, skipping invalid or non-public URLs.
    """
    for obj_key, url_key in (
        ("best_oa_location", "pdf_url"),
        ("primary_location", "pdf_url"),
        ("open_access", "oa_url"),
    ):
        url = _usable_http_url(as_dict(work.get(obj_key)).get(url_key))
        if url is not None:
            return url
    return None


# Gated on an entity-shaped tail so non-entity URLs (e.g. ORCID) fall through untouched.
_OPENALEX_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|api\.)?openalex\.org/(?:\w+/)?([a-z]\d+)/?$",
    re.IGNORECASE,
)


def _normalize_author_id(author_id: str) -> str:
    """Normalize an OpenAlex author ID, openalex.org URL, or ORCID to bare form."""
    author_id = author_id.strip()
    if m := _OPENALEX_URL_RE.match(author_id):
        return m.group(1)
    if orcidnorm.looks_like_orcid(author_id):
        return orcidnorm.normalize(author_id)
    return author_id


def _prefixed_path_id(bare_id: str, *, predicate: Callable[[str], bool], prefix: str) -> str:
    """Encode ``bare_id`` as an OpenAlex path segment, adding ``prefix`` when ``predicate`` matches."""
    encoded = quote(bare_id, safe="")
    return f"{prefix}:{encoded}" if predicate(bare_id) else encoded


def _author_path_id(bare_id: str) -> str:
    """The encoded path segment OpenAlex resolves; a bare ORCID 404s, so it takes ``orcid:``."""
    return _prefixed_path_id(bare_id, predicate=orcidnorm.looks_like_orcid, prefix="orcid")


# A ROR is `0`, six crockford-base32 characters, then two check digits. The alphabet
# excludes `i`/`l`/`o`/`u`, which is what keeps this from matching a bare OpenAlex ID.
_ROR_RE = re.compile(r"^0[0-9a-hj-km-np-tv-z]{6}\d{2}$", re.IGNORECASE)
_ROR_URL_RE = re.compile(r"^(?:https?://)?(?:www\.)?ror\.org/", re.IGNORECASE)


def _looks_like_ror(value: str) -> bool:
    """Whether ``value`` is a bare ROR, once any URL or scheme prefix is off."""
    return bool(_ROR_RE.match(value))


def _strip_repeated_prefix(value: str, prefix: str) -> str:
    """Strip one or more case-insensitive ``prefix`` occurrences from the start of ``value``."""
    n = len(prefix)
    while value[:n].lower() == prefix:
        value = value[n:].strip()
    return value


def _normalize_institution_id(institution_id: str) -> str:
    """Normalize an OpenAlex institution ID, openalex.org URL, or ROR to bare form."""
    institution_id = institution_id.strip()
    if m := _OPENALEX_URL_RE.match(institution_id):
        return m.group(1)

    institution_id = _strip_repeated_prefix(institution_id, "ror:")
    # The trailing slash too, as `_OPENALEX_URL_RE` tolerates on the other spelling.
    return _ROR_URL_RE.sub("", institution_id).strip().rstrip("/")


def _institution_path_id(bare_id: str) -> str:
    """The encoded path segment OpenAlex resolves; a bare ROR takes ``ror:``, as an ORCID does."""
    return _prefixed_path_id(bare_id, predicate=_looks_like_ror, prefix="ror")


def canonical_institution_id(institution_id: str) -> str:
    """Return a canonical institution ID for cache keying."""
    return _normalize_institution_id(institution_id).lower()


def canonical_author_id(author_id: str) -> str:
    """Return a canonical author ID for cache keying."""
    return _normalize_author_id(author_id).lower()


# PubMed's current URL and legacy ``/pubmed/`` path.
_PUBMED_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:pubmed\.ncbi\.nlm\.nih\.gov|ncbi\.nlm\.nih\.gov/pubmed)"
    r"/(\d+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)

# The whole live PMID range fits in 8 digits; ``is_pmid`` owns the bare-run floor.
_PMID_RE = re.compile(r"^\d{1,8}$")

# Live PMIDs are 7-8 digits, and a shorter bare run is likelier a hand-written label than
# one of the oldest records. Sampled, not documented, as ``_BARE_WORK_ID_FLOOR`` is.
_BARE_PMID_FLOOR = 7

# The entity letter ``_OPENALEX_URL_RE`` deliberately does not check.
# ``is_work_id`` owns the bare-run floor, as with PMIDs.
_WORK_ID_RE = re.compile(r"^W\d{1,12}$", re.IGNORECASE)

# Live work ids run 8-10 digits; nothing shorter resolves. Sampled, not documented.
_BARE_WORK_ID_FLOOR = 9

# NCBI PMC and Europe PMC article URLs.
_PMCID_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?"
    r"(?:ncbi\.nlm\.nih\.gov/pmc/articles|pmc\.ncbi\.nlm\.nih\.gov/articles|europepmc\.org/article/pmc)"
    r"/(PMC\d+)/?(?:[?#].*)?$",
    re.IGNORECASE,
)

# Canonical PMCID: PMC followed by digits (up to 10 digits covers all live/future IDs).
_PMCID_RE = re.compile(r"^PMC\d{1,10}$", re.IGNORECASE)


def _matches_tiered_id(
    identifier: str,
    *,
    normalize: Callable[[str], str],
    pattern: re.Pattern[str],
    bare_floor: int,
) -> bool:
    """Two-tier shape test: any valid length when prefixed/URL-wrapped, ``>= bare_floor`` when bare."""
    stripped = identifier.strip()
    normalized = normalize(stripped)
    if not pattern.match(normalized):
        return False
    return normalized != stripped or len(normalized) >= bare_floor


def _strip_prefix_and_url(value: str, prefix: str, url_re: re.Pattern[str]) -> str:
    """Strip whitespace, repeated ``prefix``, and unwrap ``url_re``'s group 1 when matched."""
    stripped = _strip_repeated_prefix(value.strip(), prefix)
    if m := url_re.match(stripped):
        return m.group(1)
    return stripped


def normalize_pmid(pmid: str) -> str:
    """Normalize a bare, ``pmid:``-prefixed, or PubMed URL identifier to bare digits."""
    return _strip_prefix_and_url(pmid, "pmid:", _PUBMED_URL_RE)


def is_pmid(identifier: str) -> bool:
    """Return True if ``identifier`` is a valid PMID (any 1-8 digits if prefixed/URL, >=7 bare)."""
    return _matches_tiered_id(
        identifier,
        normalize=normalize_pmid,
        pattern=_PMID_RE,
        bare_floor=_BARE_PMID_FLOOR,
    )


def normalize_work_id(work_id: str) -> str:
    """Normalize a bare, ``openalex:``-prefixed, or openalex.org URL work ID to ``W<digits>``."""
    return _strip_prefix_and_url(work_id, "openalex:", _OPENALEX_URL_RE)


def is_work_id(identifier: str) -> bool:
    """Return True if ``identifier`` is a valid OpenAlex work ID (any length if prefixed/URL, >=9 bare)."""
    return _matches_tiered_id(
        identifier,
        normalize=normalize_work_id,
        pattern=_WORK_ID_RE,
        bare_floor=_BARE_WORK_ID_FLOOR,
    )


def canonical_work_id(work_id: str) -> str:
    """Return a canonical lowercased OpenAlex work ID for cache keying."""
    return normalize_work_id(work_id).lower()


def normalize_pmcid(pmcid: str) -> str:
    """Normalize a bare, ``pmc:``/``pmcid:``-prefixed, or PMC URL identifier to ``PMC<digits>``."""
    value = pmcid.strip()
    had_prefix = False
    for prefix in ("pmcid:", "pmc:"):
        stripped = _strip_repeated_prefix(value, prefix)
        if stripped != value:
            had_prefix = True
            value = stripped
    if m := _PMCID_URL_RE.match(value):
        return f"PMC{m.group(1)[3:]}"
    if had_prefix and value.isdecimal():
        return f"PMC{value}"
    if _PMCID_RE.match(value):
        return f"PMC{value[3:]}"
    return value


def is_pmcid(identifier: str) -> bool:
    """Return True when *identifier* is a PMCID (bare ``PMC...``, prefixed, or PMC URL)."""
    return bool(_PMCID_RE.match(normalize_pmcid(identifier)))


def canonical_pmcid(pmcid: str) -> str:
    """Cache-key form for PMCIDs: lowercased ``pmc<digits>``."""
    return normalize_pmcid(pmcid).lower()


# The resolver prefixes a *response* DOI can carry: ``doinorm._DOI_URL_RE``'s host
# set, deliberately without its DOI-shape requirement on the tail.
_RESPONSE_DOI_URL_RE = re.compile(r"^https?://(?:dx\.|www\.)?doi\.org/", re.IGNORECASE)


def _canonical_from_response_doi(work_doi: Any) -> str | None:
    """Extract a canonical bare DOI from an OpenAlex response's ``doi`` field, or None."""
    if not isinstance(work_doi, str):
        return None
    return _RESPONSE_DOI_URL_RE.sub("", work_doi.strip()).lower() or None


def _meta_count(data: dict[str, Any]) -> int | None:
    """The non-negative integer ``meta.count`` from a list response, or ``None``."""
    return _non_neg_int(as_dict(data.get("meta")).get("count"))


def _extract_id(raw: Any, normalize: Callable[[str], str], pattern: re.Pattern[str]) -> str | None:
    """Extract, normalize, and shape-validate an ID value, or return None."""
    text = non_empty_str(raw)
    if text is None:
        return None
    normalized = normalize(text)
    return normalized if pattern.match(normalized) else None


def _extract_batch_pmid(work: dict[str, Any]) -> str | None:
    """The normalized bare PMID from an OpenAlex work's ``ids.pmid``, or None."""
    return _extract_id(as_dict(work.get("ids")).get("pmid"), normalize_pmid, _PMID_RE)


def _extract_batch_work_id(work: dict[str, Any]) -> str | None:
    """The canonical bare work ID from an OpenAlex work's ``id``, or None."""
    return _extract_id(work.get("id"), canonical_work_id, _WORK_ID_RE)


def work_pmid(work: dict[str, Any]) -> str | None:
    """Return the work's PMID as bare digits, or ``None``."""
    return _extract_id(as_dict(work.get("ids")).get("pmid"), normalize_pmid, _PMID_RE)


def work_pmcid(work: dict[str, Any]) -> str | None:
    """The work's canonical ``PMC<digits>`` ID, or ``None``."""
    return _extract_id(as_dict(work.get("ids")).get("pmcid"), normalize_pmcid, _PMCID_RE)


def _extract_batch_pmcid(work: dict[str, Any]) -> str | None:
    """The canonical bare PMCID from an OpenAlex work's ``ids.pmcid``, or None."""
    return _extract_id(as_dict(work.get("ids")).get("pmcid"), canonical_pmcid, _PMCID_RE)


def reconstruct_abstract(inverted_index: Any) -> str:
    """Reconstruct plain text from OpenAlex's inverted index abstract format, or ``""``."""
    if not isinstance(inverted_index, dict):
        return ""
    word_positions: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(word, str) or not isinstance(positions, list):
            continue
        word_positions.extend(
            (idx, word) for pos in positions if (idx := _non_neg_int(pos)) is not None
        )
    word_positions.sort()
    return " ".join(word for _, word in word_positions)
