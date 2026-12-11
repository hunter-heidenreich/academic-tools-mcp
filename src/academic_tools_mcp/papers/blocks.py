"""Markdown block emitters shared by :mod:`.latexml` and :mod:`.jats`. Pure."""

import re
from collections.abc import Callable, Iterable
from typing import TypeVar

_T = TypeVar("_T")

# Zero-width, and ``#`` then whitespace: exactly what ``sections._HEADING_RE`` reads.
_LEADING_HASH_RE = re.compile(r"^(?=#{1,6}\s)", re.MULTILINE)

# Caps a malformed span so one cell can't inflate the table.
MAX_SPAN = 100
DEEPEST_LEVEL = 4


def collapse(text: str) -> str:
    """Collapse runs of whitespace to single spaces."""
    return " ".join(text.split())


def escape_headings(text: str) -> str:
    """Escape every line-leading heading marker, so body text never opens a section."""
    return _LEADING_HASH_RE.sub("\\\\", text)


def span(value: str | None) -> int:
    """A ``colspan`` / ``rowspan`` attribute as a count: 1 unless a sane integer above it."""
    value = (value or "").strip()
    return min(int(value), MAX_SPAN) if value.isdecimal() and int(value) > 1 else 1


def descendants(
    node: _T, children_of: Callable[[_T], Iterable[_T]], match: Callable[[_T], bool]
) -> list[_T]:
    """Every matching descendant under ``node``, not descending into a match."""
    found: list[_T] = []
    for child in children_of(node):
        if match(child):
            found.append(child)
        else:
            found.extend(descendants(child, children_of, match))
    return found


def heading(level: int, text: str) -> str:
    """Format a markdown ATX heading clamped to ``DEEPEST_LEVEL``, or ``""`` when blank."""
    return f"{'#' * min(level, DEEPEST_LEVEL)} {text}" if text else ""


def join_blocks(blocks: Iterable[str]) -> str:
    """Join non-blank markdown blocks with blank lines and a trailing newline."""
    kept = [b for b in blocks if b.strip()]
    return "\n\n".join(kept) + "\n" if kept else ""


def pipe_table(rows: Iterable[Iterable[tuple[str, int, int]]]) -> str:
    """Rows of ``(text, colspan, rowspan)`` cells as a pipe table, first row the header.

    Spanned cells are blank, keeping every cell under its header; ``|`` is escaped here.
    """
    grid = []
    # Column -> rows a rowspan above still covers.
    covered: dict[int, int] = {}

    def skip_covered(cells: list[str]) -> None:
        while covered.get(len(cells), 0) > 0:
            covered[len(cells)] -= 1
            cells.append("")

    for row in rows:
        cells: list[str] = []
        for text, colspan, rowspan in row:
            skip_covered(cells)
            start = len(cells)
            cells.append(text.replace("|", "\\|"))
            cells.extend([""] * (colspan - 1))
            if rowspan > 1:
                covered.update(dict.fromkeys(range(start, start + colspan), rowspan - 1))
        # Covered columns past this row's last cell.
        max_covered = max((col for col, n in covered.items() if n > 0), default=-1)
        while len(cells) <= max_covered:
            if covered.get(len(cells), 0) > 0:
                covered[len(cells)] -= 1
            cells.append("")
        if any(cells):
            grid.append(cells)
    if not grid:
        return ""
    width = max(len(r) for r in grid)
    lines = ["| " + " | ".join(r + [""] * (width - len(r))) + " |" for r in grid]
    lines.insert(1, "|" + " --- |" * width)
    return "\n".join(lines)
