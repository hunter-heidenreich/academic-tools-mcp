"""The downloaded PDF on disk: is it one, and is the cached copy usable.

Separate from the transport that fetched it, because the pipeline asks these
questions about files it never downloaded — `imports.import_local_pdf`'s and
`tools/pipeline.convert_paper`'s.
"""

from pathlib import Path
from typing import Any

_PDF_MAGIC = b"%PDF-"

# Readers scan a prefix, not byte 0; a BOM or stray leading bytes is still a PDF.
PDF_HEADER_SEARCH_BYTES = 1024


def has_pdf_magic(head: bytes) -> bool:
    """Whether ``head`` opens a PDF, within the slack a real reader allows."""
    return _PDF_MAGIC in head[:PDF_HEADER_SEARCH_BYTES]


def _usable_pdf_size(path: Path) -> int | None:
    """Return byte size when ``path`` is a non-empty file with a ``%PDF-`` header, else None."""
    try:
        size = path.stat().st_size
        if size == 0:
            return None
        with path.open("rb") as f:
            return size if has_pdf_magic(f.read(PDF_HEADER_SEARCH_BYTES)) else None
    except OSError:
        return None


def is_usable_pdf(path: Path) -> bool:
    """Whether a cached PDF should be trusted as a hit.

    Gate every cached-PDF check on this, never ``Path.exists()``: it rejects
    what an interrupted or degenerate download leaves behind — a missing or
    unreadable path, a 0-byte file, an HTML landing page saved under a .pdf
    name. Not a validity proof: a file truncated after the header passes, and
    that is recoverable (the converter fails) where silently serving an empty
    file is not.
    """
    return _usable_pdf_size(path) is not None


def cached_hit(dest: Path) -> dict[str, Any] | None:
    """Return the ``{path, size_bytes, cached}`` hit for ``dest``, or None to re-download."""
    size = _usable_pdf_size(dest)
    if size is None:
        return None
    return {"path": str(dest), "size_bytes": size, "cached": True}
