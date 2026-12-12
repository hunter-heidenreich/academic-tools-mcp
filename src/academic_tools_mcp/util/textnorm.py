"""Unicode folding for diacritic-insensitive search.

NFKD-normalize then drop combining marks so "cafe" matches "café". ``fold``
returns just the folded string; the ``*_with_map`` pair also returns an index
map back to ORIGINAL offsets, which ``original_span`` reads to slice a match
out of the untransformed text.
"""

import html
import re
import unicodedata

# ASCII is NFKD-identity, non-combining and one-to-one under lower(), so such a
# run maps to itself index-for-index and skips the loop — ~4x on a whole paper.
_SEGMENT_RE = re.compile(r"[\x00-\x7f]+|[^\x00-\x7f]+")
_MARKUP_TAG_RE = re.compile(r"<[^>]*>")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def strip_markup(raw: str) -> str:
    """Strip inline XML/HTML tags, decode entities, and collapse whitespace."""
    return " ".join(html.unescape(_MARKUP_TAG_RE.sub(" ", raw)).split())


def fold_alnum(text: str, sep: str = " ") -> str:
    """NFKD-fold, lowercase, and collapse non-alphanumeric runs to ``sep``."""
    return _NON_ALNUM_RE.sub(sep, fold(text).lower()).strip(sep)


def flip_author_name(raw: str) -> str:
    """Flip ``"Last, First"`` to ``"First Last"``, leaving other names trimmed."""
    name = " ".join(raw.split())
    if "," in name:
        last, first = (part.strip() for part in name.split(",", 1))
        if first and last:
            return f"{first} {last}"
    return name


def fold(text: str) -> str:
    """NFKD-normalize ``text`` and drop combining marks. Case is left untouched."""
    if text.isascii():
        return text
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def fold_with_map(text: str) -> tuple[str, list[int]]:
    """Fold ``text``: ``(fold(text), index_map)``."""
    return _transform_with_map(text, fold_marks=True, lower=False)


def lower_with_map(text: str, *, fold: bool = False) -> tuple[str, list[int]]:
    """Lowercase ``text``, NFKD-folding first when ``fold``: ``(lowered, index_map)``."""
    return _transform_with_map(text, fold_marks=fold, lower=True)


def _transform_with_map(text: str, *, fold_marks: bool, lower: bool) -> tuple[str, list[int]]:
    """Transform ``text`` and build an index map (length ``len(transformed) + 1``) back to original offsets.

    Uses the whole-string transform for ``str.lower()`` context sensitivity (e.g. final
    Greek sigma) while mapping per original character to handle ligature/case expansions.
    """
    if text.isascii():
        return (text.lower() if lower else text), list(range(len(text) + 1))

    folded = fold(text) if fold_marks else text
    transformed = folded.lower() if lower else folded

    index_map: list[int] = []
    for segment in _SEGMENT_RE.finditer(text):
        start, end = segment.span()
        if text[start].isascii():
            index_map.extend(range(start, end))
            continue
        for orig_idx in range(start, end):
            decomposed = (
                unicodedata.normalize("NFKD", text[orig_idx]) if fold_marks else text[orig_idx]
            )
            for char in decomposed:
                if fold_marks and unicodedata.combining(char):
                    continue
                index_map.extend((orig_idx,) * (len(char.lower()) if lower else 1))
    index_map.append(len(text))
    return transformed, index_map


def original_span(index_map: list[int], start: int, end: int) -> tuple[int, int]:
    """Map transformed span ``[start, end)`` back to original ``[lo, hi)`` (widening partial expansions)."""
    lo = index_map[start]
    if end <= start:
        return lo, lo
    return lo, max(index_map[end], index_map[end - 1] + 1)
