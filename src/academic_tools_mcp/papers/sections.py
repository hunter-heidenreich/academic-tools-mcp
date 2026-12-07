"""Markdown structure: sections, sub-headings, and in-document search.

Pure — text in, dicts out. No filesystem, cache or asyncio, so corpus search and
the section reader depend on it without pulling in the converter.

**One heading scan.** Every function here bar ``first_section_heading``, plus
``corpus.search``, routes through :func:`_scan`; that one short-circuits on the
first heading instead of parsing the document. A second implementation is
agent-visible: drop the empty-section filter and a search hit names a section the
reader's index lacks; return a title instead of an index and the agent's chain
into ``get_paper_section`` dies on "Ambiguous section title" whenever a paper
repeats a heading.
"""

import re
from typing import Any, NamedTuple

from ..util import textnorm

# Rough characters-per-token for English prose; approx_tokens is an estimate, not a count.
_CHARS_PER_TOKEN = 4

# Heading lines: captures (level, title). Matched per line, so no re.MULTILINE.
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")

# First H1/H2 heading scan: multiline with non-newline whitespace so we stop at the
# first title without materialising ``markdown.split("\n")`` over a full paper.
_FIRST_SECTION_HEADING_RE = re.compile(r"^#{1,2}[^\S\n]+(.+)$", re.MULTILINE)

# Fixed, not adaptive: H1 and H2 both open a section (converters disagree on which
# level the paper title gets), H3 is the sub-heading level, H4+ are ignored.
_SECTION_LEVELS: frozenset[int] = frozenset({1, 2})
_SUB_LEVEL: int = 3


class Section(NamedTuple):
    r"""One section's span in a markdown document.

    ``start``/``end`` are line indices into ``markdown.split("\n")``; the
    heading line itself is excluded, so ``lines[start:end]`` is the body.
    """

    title: str
    start: int
    end: int
    h3s: tuple[str, ...]

    def body(self, lines: list[str]) -> str:
        """The section's text, stripped — exactly what a reader receives."""
        return "\n".join(lines[self.start : self.end]).strip()


def _scan(markdown: str) -> tuple[list[str], list[Section], bool]:
    """The one heading scan: ``(lines, spans, any_real_section_heading)``.

    Sections whose body is blank are dropped, so the indices returned here are
    the indices ``get_section_content`` accepts. The lines and the detection
    flag ride along: every caller needs the lines to slice a body, and re-splitting
    is a second pass.
    """
    lines = markdown.split("\n")
    spans: list[Section] = []
    title = "Preamble"
    start = 0
    h3s: list[str] = []
    detected = False

    for i, line in enumerate(lines):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        level = len(m.group(1))
        if level in _SECTION_LEVELS:
            detected = True
            spans.append(Section(title, start, i, tuple(h3s)))
            title = m.group(2).strip()
            start = i + 1
            h3s = []
        elif level == _SUB_LEVEL:
            h3s.append(m.group(2).strip())

    spans.append(Section(title, start, len(lines), tuple(h3s)))
    # Same as body(lines) == "", without materialising every body or stripped line.
    non_empty = [
        sp for sp in spans if any(ln and not ln.isspace() for ln in lines[sp.start : sp.end])
    ]
    return lines, non_empty, detected


def section_boundaries(markdown: str) -> list[Section]:
    """Split ``markdown`` into sections at H1/H2 headings. See :func:`_scan`."""
    return _scan(markdown)[1]


def has_detected_sections(markdown: str) -> bool:
    """Whether any real H1/H2 heading was found.

    A document with none collapses to one synthetic "Preamble", indistinguishable
    from a paper that genuinely has one section unless the caller is told.
    """
    return first_section_heading(markdown) is not None


def first_section_heading(markdown: str) -> str | None:
    """The document's first H1/H2 heading text, or ``None`` if it has none.

    Not ``section_boundaries(md)[0].title``, which is ``"Preamble"`` for the
    span before the first heading — and which drops a heading with no body.
    """
    m = _FIRST_SECTION_HEADING_RE.search(markdown)
    return m.group(1).strip() if m is not None else None


def section_at_offset(markdown: str, offset: int) -> tuple[int, str] | None:
    """Return ``(section_index, title)`` for a character offset, or None.

    The index is the one ``get_section_content`` accepts, so a corpus-search
    hit can be chained straight into ``get_paper_section`` without going
    through an ambiguous title.
    """
    if offset < 0:
        return None
    spans = section_boundaries(markdown)
    if not spans:
        return None

    # Newlines strictly before the offset; str.count clamps its own end.
    line_no = markdown.count("\n", 0, offset)
    # Ordered and disjoint but not contiguous, so the first span ending past
    # line_no wins; a heading line resolves forward, to the section it opens.
    for index, sp in enumerate(spans):
        if line_no < sp.end:
            return index, sp.title
    # Past the last surviving span: a trailing empty section was filtered out.
    last = len(spans) - 1
    return last, spans[last].title


def parse_sections(markdown: str) -> list[dict[str, Any]]:
    """Parse markdown into sections with sub-heading previews.

    Returns ``{index, title, h3s, approx_tokens}`` per section.

    Content before the first heading is captured as a "Preamble" section.
    """
    lines, spans, _ = _scan(markdown)
    return _section_dicts(lines, spans)


def parse_sections_and_detect(markdown: str) -> tuple[list[dict[str, Any]], bool]:
    """:func:`parse_sections` and :func:`has_detected_sections` in one scan.

    What every writer of a sections-cache entry wants; the entry carries both.
    """
    lines, spans, detected = _scan(markdown)
    return _section_dicts(lines, spans), detected


def _section_dicts(lines: list[str], spans: list[Section]) -> list[dict[str, Any]]:
    """Render scanned spans as the agent-facing section index."""
    return [
        {
            "index": index,
            "title": sp.title,
            # A list, not the stored tuple: the index is serialised to JSON.
            "h3s": list(sp.h3s),
            # The stripped body, so the index and the reader agree.
            "approx_tokens": max(1, len(sp.body(lines)) // _CHARS_PER_TOKEN),
        }
        for index, sp in enumerate(spans)
    ]


# Chars of context each side of an in-paper match: enough to judge relevance, no more.
_FIND_SNIPPET_WINDOW = 60


def find_in_markdown(
    markdown: str,
    query: str,
    *,
    max_results: int = 20,
    case_sensitive: bool = False,
    whole_words: bool = False,
    normalize: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Scan markdown for ``query``: ``(hits, truncated)``.

    Each hit is ``{section_index, section, char_offset, match, snippet}``.
    ``char_offset`` indexes the text ``get_section_content`` returns for the
    same section — both slice through :meth:`Section.body` — so a hit chains
    straight into ``get_paper_section``.

    Under ``normalize`` the match runs on folded text but every reported value
    is sliced from the original, via ``textnorm``'s position map. A query
    matching part of one character's expansion (the "f" of a "fi" ligature)
    reports the whole original character as ``match``.

    ``truncated`` means more matches exist beyond ``max_results``, not merely
    that the cap was reached.
    """
    if not query:
        return [], False

    lines, spans, _ = _scan(markdown)

    if normalize:
        folded_query = textnorm.fold(query)
        if not folded_query:
            # All combining marks: an empty pattern would match at every position.
            return [], False
        pattern = re.escape(folded_query)
    else:
        pattern = re.escape(query)
    if whole_words:
        pattern = rf"\b{pattern}\b"
    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(pattern, flags)

    hits: list[dict[str, Any]] = []
    for section_index, span in enumerate(spans):
        section_text = span.body(lines)
        if normalize:
            search_text, index_map = textnorm.fold_with_map(section_text)
        else:
            search_text, index_map = section_text, None
        for match in regex.finditer(search_text):
            if len(hits) >= max_results:
                return hits, True
            if index_map is None:
                pos = match.start()
                matched = match.group()
            else:
                pos, span_end = textnorm.original_span(index_map, match.start(), match.end())
                matched = section_text[pos:span_end]
            ws = max(0, pos - _FIND_SNIPPET_WINDOW)
            we = min(len(section_text), pos + len(matched) + _FIND_SNIPPET_WINDOW)
            # So the snippet renders on one line in the agent's view.
            snippet = section_text[ws:we].replace("\n", " ").strip()
            hits.append(
                {
                    "section_index": section_index,
                    "section": span.title,
                    "char_offset": pos,
                    "match": matched,
                    "snippet": snippet,
                }
            )
    return hits, False


def _resolve_titles(
    query: str, titles: list[str], spans: list[Section]
) -> list[tuple[int, Section]]:
    """Exact title matches, else substring ones, over already-normalised titles.

    Exact before substring, because a title an agent copied out of the section index
    verbatim must resolve: "Introduction" beside "Introduction and Related Work" is
    the common shape, and substring alone dead-ends it on "Ambiguous section title".
    """
    exact = [
        (i, sp) for i, (sp, title) in enumerate(zip(spans, titles, strict=True)) if title == query
    ]
    if exact:
        return exact
    return [
        (i, sp) for i, (sp, title) in enumerate(zip(spans, titles, strict=True)) if query in title
    ]


def _match_section_title(section: str, spans: list[Section]) -> list[tuple[int, Section]]:
    """Sections matching ``section``, case- and diacritic-insensitively.

    Two passes, each trying exact then substring: lowercased, then diacritic-folded.
    The folded pass runs only when the lowercased one finds nothing, so folding can
    widen a miss into a hit ("Resume" → "Résumé") but never turns a resolving
    query into an ambiguity error — which is also why the exact tier compares
    lowercased-but-unfolded: fold it and a paper carrying both spellings stops
    resolving either.
    """
    titles = [sp.title.lower() for sp in spans]
    matches = _resolve_titles(section.lower(), titles, spans)
    if matches:
        return matches
    folded = [textnorm.fold(title).lower() for title in titles]
    return _resolve_titles(textnorm.fold(section).lower(), folded, spans)


_EMPTY_MARKDOWN_ERROR: dict[str, Any] = {
    "error": "The converted markdown for this paper is empty — no readable text.",
    "suggestion": (
        "The PDF probably has no extractable text layer (a scan or an "
        "image-only document). Re-run convert_paper with force_refresh=True "
        "to try again, or check the PDF opens and contains selectable text."
    ),
    "retryable": False,
}


def _slice_text(full_content: str, *, offset: int, max_chars: int, kind: str) -> dict[str, Any]:
    """Slice ``full_content`` at ``[offset : offset + max_chars]`` with paging metadata."""
    total_chars = len(full_content)
    if offset > total_chars:
        return {"error": f"offset {offset} is beyond {kind} length {total_chars}"}

    end_offset = min(offset + max_chars, total_chars)
    slice_content = full_content[offset:end_offset]
    has_more = end_offset < total_chars
    return {
        "content": slice_content,
        "offset": offset,
        "chars_returned": len(slice_content),
        "total_chars": total_chars,
        "approx_tokens": max(1, total_chars // _CHARS_PER_TOKEN),
        "has_more": has_more,
        "next_offset": end_offset if has_more else None,
    }


def _validate_slice_args(offset: int, max_chars: int) -> dict[str, Any] | None:
    """Validate paging bounds shared by section and full-document readers."""
    if max_chars <= 0:
        return {"error": f"max_chars must be positive, got {max_chars}"}
    if offset < 0:
        return {"error": f"offset must be non-negative, got {offset}"}
    return None


def get_section_content(
    markdown: str,
    section: int | str,
    offset: int = 0,
    max_chars: int = 16000,
) -> dict[str, Any]:
    """Retrieve a slice of a section's content by index or title.

    Args:
        markdown: Full markdown text.
        section: Integer index, or a title — matched case-insensitively, preferring an
            exact title over a substring of a longer one, and falling back to a
            diacritic-folded comparison when neither matches.
        offset: Starting character offset within the section; pass ``next_offset``
            from a previous call to page through.
        max_chars: Slice size in characters (~4 per token). Must be positive.

    Returns:
        On success: ``{index, title, content, offset, chars_returned, total_chars,
        approx_tokens, has_more, next_offset}``; ``approx_tokens`` and ``total_chars``
        describe the full section, not the slice. On error: ``{"error": ...}``, which
        lists the available titles for an unknown section name.
    """
    if err := _validate_slice_args(offset, max_chars):
        return err

    lines, spans, _ = _scan(markdown)

    if not spans:
        # A converter exits 0 on a 0-page or image-only PDF; beats "out of range (0--1)".
        return dict(_EMPTY_MARKDOWN_ERROR)

    if isinstance(section, int):
        if not 0 <= section < len(spans):
            return {"error": f"Section index {section} out of range (0-{len(spans) - 1})"}
        resolved_index, span = section, spans[section]
    else:
        matches = _match_section_title(section, spans)
        if len(matches) == 1:
            resolved_index, span = matches[0]
        elif len(matches) > 1:
            titles = [sp.title for _, sp in matches]
            return {"error": f"Ambiguous section title '{section}'. Matches: {titles}"}
        else:
            titles = [sp.title for sp in spans]
            return {"error": f"No section matching '{section}'. Available: {titles}"}

    sliced = _slice_text(span.body(lines), offset=offset, max_chars=max_chars, kind="section")
    if "error" in sliced:
        return sliced
    return {
        "index": resolved_index,
        "title": span.title,
        **sliced,
    }


def get_markdown_content(
    markdown: str,
    offset: int = 0,
    max_chars: int = 100000,
) -> dict[str, Any]:
    """Retrieve a slice of the full converted markdown document.

    Args:
        markdown: Full markdown text.
        offset: Starting character offset within the document; pass ``next_offset``
            from a previous call to page through.
        max_chars: Slice size in characters (~4 per token). Must be positive.

    Returns:
        On success: ``{content, offset, chars_returned, total_chars,
        approx_tokens, has_more, next_offset}``; ``approx_tokens`` and
        ``total_chars`` describe the full document, not the slice. On error:
        ``{"error": ...}``.
    """
    if err := _validate_slice_args(offset, max_chars):
        return err

    _, spans, _ = _scan(markdown)
    if not spans:
        return dict(_EMPTY_MARKDOWN_ERROR)

    return _slice_text(markdown.strip(), offset=offset, max_chars=max_chars, kind="document")
