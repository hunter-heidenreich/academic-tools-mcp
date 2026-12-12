"""PDF-to-markdown conversion and section-level access.

Layers:

* :mod:`.sections` — pure markdown structure: split sections, locate offsets, search.
* :mod:`.index` — on-disk section index and per-paper ``sections_lock``.
* :mod:`.convert` — converter subprocesses, markup rendering (:mod:`.latexml`, :mod:`.jats`),
  and the global single-conversion gate.

Artifact naming lives in :mod:`academic_tools_mcp.store.stems` (not re-exported here).
"""

from .convert import MarkupMode, convert_markup, convert_pdf
from .index import (
    drop_derived,
    get_or_parse_sections,
    recorded_canonical_id,
    recorded_conversion_mode,
    rekey_sections,
    sections_lock,
    sections_summary,
    store_markdown_and_index,
)
from .sections import (
    find_in_markdown,
    first_section_heading,
    get_markdown_content,
    get_section_content,
    parse_sections,
    section_at_offset,
)

__all__ = [
    "MarkupMode",
    "convert_markup",
    "convert_pdf",
    "drop_derived",
    "find_in_markdown",
    "first_section_heading",
    "get_markdown_content",
    "get_or_parse_sections",
    "get_section_content",
    "parse_sections",
    "recorded_canonical_id",
    "recorded_conversion_mode",
    "rekey_sections",
    "section_at_offset",
    "sections_lock",
    "sections_summary",
    "store_markdown_and_index",
]
