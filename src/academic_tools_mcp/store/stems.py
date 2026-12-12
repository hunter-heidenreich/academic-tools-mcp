"""Cache artifact naming: the one sanitizer every derived path routes through.

A canonical identifier becomes a filesystem-safe stem here and nowhere else, so a
paper's PDF, its markdown and its section-index key cannot disagree about which file
belongs to it. Below the conversion pipeline, so a provider can name a PDF without
importing a converter.
"""

import contextlib
import hashlib
import os
import re
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from . import cache


class ScannedFile(NamedTuple):
    """One regular artifact file under ``CACHE_ROOT/<ns>/<entity>/``."""

    namespace: str
    stem: str
    path: str
    mtime_ns: int
    size: int


def is_internal_namespace(name: str) -> bool:
    """Whether ``name`` is a private/internal ``CACHE_ROOT`` directory (``__*``)."""
    return name.startswith("__")


def iter_namespace_dirs(*, skip_internal: bool = False) -> list[os.DirEntry[str]]:
    """Namespace directories under ``CACHE_ROOT``, or ``[]`` if absent/unreadable."""
    try:
        with os.scandir(cache.CACHE_ROOT) as entries:
            return [
                e
                for e in entries
                if e.is_dir() and (not skip_internal or not is_internal_namespace(e.name))
            ]
    except OSError:
        return []


def scan_artifacts(
    namespace: str,
    ns_path: Path,
    entity: str,
    suffix: str,
) -> list[ScannedFile]:
    """Scan ``ns_path / entity`` for regular files ending with ``suffix``, carrying ``stat``."""
    out: list[ScannedFile] = []
    try:
        with os.scandir(ns_path / entity) as entries:
            for entry in entries:
                if not entry.name.endswith(suffix):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if not entry.is_file():
                    continue
                out.append(
                    ScannedFile(
                        namespace,
                        entry.name.removesuffix(suffix),
                        entry.path,
                        st.st_mtime_ns,
                        st.st_size,
                    )
                )
    except OSError:
        return []
    return out


def safe_stem(canonical: str) -> str:
    """Map a canonical id to a filesystem/shell-safe stem (percent-encoded, ``/`` -> ``_``)."""
    return quote(canonical, safe="").replace("%2F", "_")


# Invariant: exactly ``safe_stem``'s output alphabet — ``quote``'s unreserved set, plus ``%``.
_MIGRATED_STEM_RE = re.compile(r"\A[A-Za-z0-9._%~-]*\Z")


def _needs_stem_migration(stem: str) -> bool:
    """Whether ``stem`` was written under a pre-``safe_stem`` filename rule."""
    return not _MIGRATED_STEM_RE.match(stem)


_MIGRATABLE_SUFFIXES = frozenset({".pdf", ".md"})


def list_dir(path: Path) -> list[Path]:
    """Return sorted materialized directory entries, or ``[]`` on ``OSError``."""
    try:
        return sorted(path.iterdir())
    except OSError:
        return []


def migrate_legacy_stems() -> int:
    """Migrate cached PDFs/markdown written under pre-``safe_stem`` filename rules.

    Uses ``os.link`` + unlink instead of ``os.replace`` so concurrent servers or
    colliding legacy stems never overwrite an existing file (filesystems without
    hard links simply leave legacy names intact). Returns the number of files moved.
    """
    moved = 0
    for namespace_dir in list_dir(cache.CACHE_ROOT):
        for entity in ("pdfs", "markdown"):
            for path in list_dir(namespace_dir / entity):
                # A ``.tmp`` shares its destination's legacy stem; renaming breaks ``os.replace``.
                if path.suffix not in _MIGRATABLE_SUFFIXES:
                    continue
                if not _needs_stem_migration(path.stem):
                    continue
                if not path.is_file():
                    continue
                target = path.with_name(safe_stem(path.stem) + path.suffix)
                try:
                    os.link(path, target)
                except FileExistsError:
                    # Same file: a move an earlier run left half-done, so finish it.
                    # A different one: a real collision — leave both, overwrite neither.
                    with contextlib.suppress(OSError):
                        if path.samefile(target):
                            path.unlink()
                            moved += 1
                    continue
                except OSError:
                    continue
                # A failure here strands a duplicate, which the next run collects.
                with contextlib.suppress(OSError):
                    path.unlink()
                moved += 1
    return moved


# Cache key for section index JSON — deliberately ``safe_stem`` itself so the key
# agrees with the markdown filename beside it (a stem recovered off disk is already
# ``safe_stem`` output and is used as-is without re-sanitizing).
sections_key = safe_stem


def markdown_path_for_stem(namespace: str, stem: str) -> Path:
    """Markdown path for a stem already on disk (used as-is without re-sanitizing)."""
    return cache.cache_dir(namespace, "markdown") / (stem + ".md")


def markdown_path(namespace: str, canonical: str) -> Path:
    """Return the cache path for converted markdown."""
    return markdown_path_for_stem(namespace, safe_stem(canonical))


def pdf_path(namespace: str, canonical: str) -> Path:
    """Return the cache path for a downloaded PDF."""
    return cache.cache_dir(namespace, "pdfs") / (safe_stem(canonical) + ".pdf")


def checksum_text(markdown: str) -> str:
    """SHA-256 hex digest of ``markdown`` as UTF-8 bytes (matches ``atomic.write_text``)."""
    return hashlib.sha256(markdown.encode("utf-8")).hexdigest()
