"""Local PDF and pre-converted markdown imports, plus cache re-filing and migrations."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from . import papers, routing
from .download import artifact
from .net import stats
from .providers import acl, arxiv
from .routing import Target, resolve_target
from .store import atomic, cache, stems
from .util import config, doinorm

IMPORT_SUGGESTION = (
    "Fetch the PDF yourself (publisher site, institutional access, browser, curl), "
    "then call import_paper(file_path, identifier) with the SAME identifier — it is "
    "cached in the right namespace, so convert_paper → get_paper_sections → "
    "get_paper_section find it. import_paper also takes pre-converted .md/.markdown, "
    "which skips convert_paper."
)

_RefileOutcome = Literal["moved", "linked"]

# Covers the `arXiv:` prefix, every abs/pdf URL host, and the `10.48550/arXiv.` DOI.
_ARXIV_MARKER = "arxiv"


def _slash_candidates(stem: str) -> tuple[str, str, str]:
    """Candidate unquoted identifiers for a stored *stem* whose ``_`` may have been ``/``."""
    return (
        unquote(stem),
        unquote(stem.replace("_", "/", 1)),
        unquote(stem.replace("_", "/")),
    )


def _refile_artifact(
    src_ns: str,
    src_path: Path,
    dst_ns: str,
    dst_path: Path,
    dst_canonical: str,
    outcome: _RefileOutcome,
    *,
    carry_sections: bool = False,
) -> bool:
    """Place ``src_path`` onto ``dst_path`` and carry its sections index when ``carry_sections``."""
    if not _place(src_path, dst_path, outcome):
        return False
    if carry_sections:
        _carry_sections(src_ns, src_path.stem, dst_ns, dst_canonical, outcome)
    return True


def _migrate_stems(
    source_namespaces: tuple[str, ...],
    dest_namespace: str,
    classify: Callable[[str], tuple[str, _RefileOutcome] | None],
) -> int:
    """Re-file matching PDF/markdown stems from *source_namespaces* into *dest_namespace*."""
    refiled = 0
    for source_ns in source_namespaces:
        for entity, expected_suffix in (("pdfs", ".pdf"), ("markdown", ".md")):
            target_dir = cache.cache_dir(dest_namespace, entity)
            for path in stems.list_dir(cache.cache_dir(source_ns, entity)):
                if path.suffix != expected_suffix:
                    continue
                claim = classify(path.stem)
                if claim is None:
                    continue
                recovered, outcome = claim
                dst_stem = stems.safe_stem(recovered)
                if source_ns == dest_namespace and dst_stem == path.stem:
                    continue
                refiled += _refile_artifact(
                    source_ns,
                    path,
                    dest_namespace,
                    target_dir / (dst_stem + path.suffix),
                    recovered,
                    outcome,
                    carry_sections=(entity == "markdown"),
                )
    return refiled


def migrate_misrouted_arxiv() -> int:
    """Re-file legacy ``manual`` stems that now route to ``arxiv``, carrying section indexes.

    Idempotent and best-effort, run once at startup (like :func:`refile_traded_stems`).
    Returns the number of files moved or linked.
    """
    return _migrate_stems((routing.NAMESPACE,), arxiv.NAMESPACE, _misrouted_arxiv_id)


def migrate_acl_stems() -> int:
    """Re-file DOI-keyed ACL stems and ACL-shaped ``manual`` stems onto the Anthology ID.

    Idempotent and best-effort, once at startup; returns files re-filed. Opaque
    hosted DOIs are left to :func:`refile_hosted_doi_stems`.
    """
    return _migrate_stems((acl.NAMESPACE, routing.NAMESPACE), acl.NAMESPACE, _misfiled_anthology_id)


def _misfiled_anthology_id(stem: str) -> tuple[str, _RefileOutcome] | None:
    """The Anthology ID the router gives a stored stem, trying ``_`` as ``/``; else ``None``."""
    for candidate in _slash_candidates(stem):
        target = resolve_target(candidate)
        if target["namespace"] == acl.NAMESPACE:
            return target["canonical"], "moved"
    return None


def _carry_sections(
    src_namespace: str,
    src_stem: str,
    dst_namespace: str,
    dst_canonical: str,
    outcome: _RefileOutcome,
) -> None:
    """Carry a re-filed markdown's section index to its new key; drop the old one if moved.

    Carried, not re-derived, so ``conversion_mode`` survives.
    """
    papers.rekey_sections(src_namespace, src_stem, dst_namespace, dst_canonical)
    if outcome == "moved":
        cache.invalidate(src_namespace, "sections", src_stem)


def _place(path: Path, target: Path, outcome: _RefileOutcome) -> bool:
    """Move or hard-link *path* onto *target* without overwriting or raising; returns success."""
    if not path.is_file() or target.exists():
        return False

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if outcome == "moved":
            path.rename(target)
        else:
            os.link(path, target)
    except OSError:
        return False
    return True


def _misrouted_arxiv_id(stem: str) -> tuple[str, _RefileOutcome] | None:
    """Return ``(canonical_arxiv_id, outcome)`` for a ``manual`` stem, or ``None``.

    Moves stems that are unambiguously arXiv; hard-links stems where ``_`` could
    have been a literal underscore in a freeform label.
    """
    names_arxiv = _ARXIV_MARKER in unquote(stem).lower()
    for repaired, recovered in enumerate(_slash_candidates(stem)):
        if arxiv.is_arxiv_id(recovered):
            exclusive = not repaired or names_arxiv
            return arxiv.canonical_arxiv_id(recovered), "moved" if exclusive else "linked"
    return None


def _traded_sources(
    raw_identifier: str, *, normalize: Callable[[str], str], prefix: str
) -> list[tuple[Target, _RefileOutcome]]:
    """Candidate targets for a traded non-DOI import (PMID/PMCID/work ID) and their re-file modes.

    Explicitly prefixed/URL forms (``is_pmid`` / ``is_pmcid`` / ``is_work_id``)
    move; bare IDs are hard-linked.
    """
    bare = normalize(raw_identifier)

    sources: list[tuple[Target, _RefileOutcome]] = []
    seen: set[str] = set()
    for spelling in (raw_identifier, f"{prefix}{bare}", bare):
        target = resolve_target(spelling)
        if target["canonical"] in seen:
            continue
        seen.add(target["canonical"])
        exclusive = normalize(target["canonical"]) != target["canonical"]
        sources.append((target, "moved" if exclusive else "linked"))
    return sources


def refile_traded_stems(
    raw_identifier: str,
    doi: str,
    *,
    normalize: Callable[[str], str],
    prefix: str,
) -> int:
    """Re-file an import stored under a traded identifier (PMID/PMCID/work ID) onto its resolved stem.

    Caller holds the destination's ``papers.sections_lock``. Returns files re-filed; never raises.
    """
    return _refile_onto(
        _traded_sources(raw_identifier, normalize=normalize, prefix=prefix),
        resolve_target(doi),
    )


def refile_hosted_doi_stems(doi: str, anthology_id: str) -> int:
    """Move an import stored under a hosted DOI onto its Anthology ID stem (caller holds lock)."""
    return _refile_onto([(resolve_target(doi), "moved")], resolve_target(anthology_id))


def _refile_onto(sources: list[tuple[Target, _RefileOutcome]], dest: Target) -> int:
    """Place each source's PDF and markdown on *dest*'s stems."""
    dest_markdown = stems.markdown_path(dest["namespace"], dest["canonical"])

    refiled = 0
    for src, outcome in sources:
        src_markdown = stems.markdown_path(src["namespace"], src["canonical"])
        refiled += _place(src["pdf_path"], dest["pdf_path"], outcome)
        refiled += _refile_artifact(
            src["namespace"],
            src_markdown,
            dest["namespace"],
            dest_markdown,
            dest["canonical"],
            outcome,
            carry_sections=True,
        )
    return refiled


def _allowed_import_dirs() -> list[Path] | None:
    """Resolve ``IMPORT_ALLOWED_DIRS`` (``os.pathsep``-separated) into canonical paths, or ``None``."""
    raw = config.get("IMPORT_ALLOWED_DIRS")
    if not raw:
        return None
    dirs = [
        Path(part.strip()).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()
    ]
    return dirs or None


def _prepare_import(file_path: str, identifier: str) -> tuple[Path, Target] | dict[str, Any]:
    """Validate import arguments and resolve the source path and cache target."""
    if not doinorm.normalize(identifier):
        return {
            "error": (
                f"Blank identifier: {identifier!r}. Pass the paper's DOI, arXiv ID, "
                "or a freeform label — it is the cache key the rest of the pipeline "
                "looks the file up by."
            )
        }
    source = Path(file_path).expanduser().resolve()
    allowed = _allowed_import_dirs()
    if allowed is not None and not any(source.is_relative_to(root) for root in allowed):
        return {
            "error": (
                f"Import path {file_path!r} is outside IMPORT_ALLOWED_DIRS. "
                "Move the file into an allowed directory or update IMPORT_ALLOWED_DIRS."
            )
        }
    if not source.exists():
        return {"error": f"File not found: {file_path}"}
    if not source.is_file():
        return {"error": f"Not a file: {file_path}"}
    return source, resolve_target(identifier)


def import_local_pdf(
    file_path: str, identifier: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Copy a local PDF into the cache under the routed namespace (caller holds ``sections_lock``).

    Drops derived markdown and sections when overwriting or when ``force_refresh`` is set.
    """
    prepared = _prepare_import(file_path, identifier)
    if isinstance(prepared, dict):
        return prepared
    source, target = prepared

    try:
        with source.open("rb") as f:
            header = f.read(artifact.PDF_HEADER_SEARCH_BYTES)
    except OSError as e:
        return {"error": f"Could not read file {file_path}: {e}"}

    if not artifact.has_pdf_magic(header):
        return {
            "error": (
                f"Not a PDF: {file_path} (missing %PDF- header). "
                "If this is pre-converted text, save it as .md/.markdown and "
                "re-import."
            )
        }

    namespace = target["namespace"]
    canonical = target["canonical"]
    dest = target["pdf_path"]

    existed = dest.exists()
    if not force_refresh:
        hit = artifact.cached_hit(dest)
        if hit is not None:
            return {"identifier": canonical, "namespace": namespace, **hit}

    try:
        atomic.copy(source, dest)
        size_bytes = dest.stat().st_size
    except OSError as e:
        stats.incr(namespace, "cache_write_failures")
        return {"error": f"Could not copy {file_path} into the cache: {e}"}

    result: dict[str, Any] = {
        "identifier": canonical,
        "namespace": namespace,
        "path": str(dest),
        "size_bytes": size_bytes,
        "cached": False,
    }

    if existed or force_refresh:
        papers.drop_derived(namespace, canonical)
        result["cascaded_invalidated"] = ["markdown", "sections"]

    return result


def _read_utf8(
    path: Path,
    *,
    subject: str,
    decode_hint: str,
    read_prefix: str,
) -> str | dict[str, Any]:
    """Read a UTF-8 file, returning its text or a structured ``{"error": ...}`` dict."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        return {"error": f"{subject} ({e.reason} at byte {e.start}){decode_hint}"}
    except OSError as e:
        return {"error": f"{read_prefix}: {e}"}


def import_markdown(
    file_path: str, identifier: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Copy a local markdown file into the cache and index its sections (caller holds ``sections_lock``)."""
    prepared = _prepare_import(file_path, identifier)
    if isinstance(prepared, dict):
        return prepared
    source, target = prepared

    namespace = target["namespace"]
    canonical = target["canonical"]
    md_path = stems.markdown_path(namespace, canonical)

    cached = not force_refresh and md_path.exists()
    if cached:
        # Re-parse cached markdown rather than reading the index, which could disagree.
        markdown = _read_utf8(
            md_path,
            subject=f"Cached markdown for {identifier!r} is not valid UTF-8",
            decode_hint=" — the cache entry is corrupt. Re-import with force_refresh=True.",
            read_prefix=f"Could not read cached markdown for {identifier!r}",
        )
        if isinstance(markdown, dict):
            return markdown
        sections = papers.parse_sections(markdown)
    else:
        markdown = _read_utf8(
            source,
            subject=f"Could not decode {file_path} as UTF-8",
            decode_hint=". Re-save the file as UTF-8 and retry.",
            read_prefix=f"Could not read file {file_path}",
        )
        if isinstance(markdown, dict):
            return markdown
        stored = papers.store_markdown_and_index(
            namespace, canonical, md_path, markdown, "imported"
        )
        if "error" in stored:
            return stored
        sections = stored["sections"]

    return {
        "identifier": canonical,
        "namespace": namespace,
        "markdown_path": str(md_path),
        "sections": sections,
        "cached": cached,
    }
