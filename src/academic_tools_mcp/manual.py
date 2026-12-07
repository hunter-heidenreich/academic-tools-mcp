"""Import of local PDFs and pre-converted markdown, plus the two dispatchers.

An import is stored in the identifier's *own* provider namespace, so the native
pipeline tools find it with no duplicate; only an identifier no provider claims
falls back to ``manual``. ``resolve_target`` decides that, and
``resolve_metadata_source`` derives from it.
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict
from urllib.parse import unquote

from . import papers
from .download import artifact
from .net import stats
from .providers import acl, arxiv, biorxiv, openalex
from .store import atomic, cache, stems
from .util import config, doinorm

NAMESPACE = "manual"

# The one wording for the escape hatch out of every failed download: `enrich_error`
# only fills a *missing* `suggestion`, so a second copy silently outranks this one.
IMPORT_SUGGESTION = (
    "Fetch the PDF yourself (publisher site, institutional access, browser, curl), "
    "then call import_paper(file_path, identifier) with the SAME identifier — it is "
    "cached in the right namespace, so convert_paper → get_paper_sections → "
    "get_paper_section find it. import_paper also takes pre-converted .md/.markdown, "
    "which skips convert_paper."
)

MetadataSource = Literal["arxiv", "biorxiv", "acl_anthology", "openalex"]
RefileOutcome = Literal["moved", "linked"]

# Covers the `arXiv:` prefix, every abs/pdf URL host, and the `10.48550/arXiv.` DOI.
_ARXIV_MARKER = "arxiv"


class Target(TypedDict):
    """Where an identifier's PDF and markdown belong."""

    namespace: str
    canonical: str
    pdf_path: Path


# Provider routing — store in the right namespace automatically


class _Route(NamedTuple):
    """One provider's claim on an identifier, and where it files it."""

    claims: Callable[[str], bool]
    namespace: str
    canonical_key: Callable[[str], str]
    pdf_path: Callable[[str], Path]


# Ordered: an arXiv id is not a DOI, an ACL DOI is, so the generic fallback comes last.
_ROUTES = (
    _Route(arxiv.is_arxiv_id, arxiv.NAMESPACE, arxiv.canonical_arxiv_id, arxiv.pdf_path),
    _Route(acl.is_anthology_id, acl.NAMESPACE, acl.canonical_key, acl.pdf_path),
    _Route(biorxiv.is_biorxiv_doi, biorxiv.NAMESPACE, biorxiv.canonical_key, biorxiv.pdf_path),
)


def resolve_target(identifier: str) -> Target:
    """Detect the target provider from *identifier* and return routing info.

    Anything no provider claims falls back to ``manual``, keyed by
    ``doinorm.canonical`` of it — so a label is case-folded too.
    """
    normalized = doinorm.normalize(identifier)

    for route in _ROUTES:
        if route.claims(normalized):
            canonical = route.canonical_key(normalized)
            return Target(
                namespace=route.namespace,
                canonical=canonical,
                pdf_path=route.pdf_path(canonical),
            )

    canonical = doinorm.canonical(normalized)
    return Target(
        namespace=NAMESPACE,
        canonical=canonical,
        pdf_path=_manual_pdf_path(canonical),
    )


_METADATA_SOURCE_BY_NAMESPACE: dict[str, MetadataSource] = {
    arxiv.NAMESPACE: "arxiv",
    biorxiv.NAMESPACE: "biorxiv",
    acl.NAMESPACE: "acl_anthology",
}


def resolve_metadata_source(identifier: str) -> MetadataSource | None:
    """Detect which provider should serve *metadata* for *identifier*.

    ``None`` when nothing claims it. Derived from :func:`resolve_target`, not a
    second pass over the shapes, so storage and metadata cannot disagree; only
    the ``manual`` fallback re-tests its key.
    """
    target = resolve_target(identifier)

    if source := _METADATA_SOURCE_BY_NAMESPACE.get(target["namespace"]):
        return source

    if doinorm.looks_like_doi(target["canonical"]) or openalex.is_work_id(identifier):
        return "openalex"
    return None


def _slash_candidates(stem: str) -> tuple[str, str, str]:
    """Candidate unquoted identifiers for a stored *stem* whose ``_`` may have been ``/``."""
    return (
        unquote(stem),
        unquote(stem.replace("_", "/", 1)),
        unquote(stem.replace("_", "/")),
    )


def _migrate_stems(
    source_namespaces: tuple[str, ...],
    dest_namespace: str,
    classify: Callable[[str], tuple[str, RefileOutcome] | None],
) -> int:
    """Re-file matching PDF/markdown stems from *source_namespaces* into *dest_namespace*."""
    refiled = 0
    for source_ns in source_namespaces:
        for entity in ("pdfs", "markdown"):
            target_dir = cache.cache_dir(dest_namespace, entity)
            for path in stems.list_dir(cache.cache_dir(source_ns, entity)):
                if path.suffix not in (".pdf", ".md"):
                    continue
                claim = classify(path.stem)
                if claim is None:
                    continue
                recovered, outcome = claim
                dst_stem = stems.safe_stem(recovered)
                if source_ns == dest_namespace and dst_stem == path.stem:
                    continue
                if not _place(path, target_dir / (dst_stem + path.suffix), outcome):
                    continue
                refiled += 1
                if entity == "markdown":
                    _carry_sections(source_ns, path.stem, dest_namespace, recovered, outcome)
    return refiled


def migrate_misrouted_arxiv() -> int:
    """Re-file cached files that ``resolve_target`` now routes to ``arxiv``.

    Renames as it goes: the legacy ``manual`` key kept an ``arXiv:`` prefix the
    arXiv key drops. Idempotent and best-effort, once at startup. Returns files
    re-filed, linked as well as moved.

    A re-filed markdown carries its section index to the new key, as
    :func:`refile_pmid_stems` does: re-deriving would reset ``conversion_mode``,
    and an operator's own markdown would lose the ``"imported"`` marker that
    keeps ``tools/pipeline``'s download cascade from deleting it.
    """
    return _migrate_stems((NAMESPACE,), arxiv.NAMESPACE, _misrouted_arxiv_id)


def migrate_acl_stems() -> int:
    """Re-file DOI-keyed ACL stems and ACL-shaped ``manual`` stems onto the Anthology ID.

    Idempotent and best-effort, once at startup; returns files re-filed. Opaque
    hosted DOIs are left to :func:`refile_hosted_doi_stems`.
    """

    def _classify(stem: str) -> tuple[str, RefileOutcome] | None:
        key = _misfiled_anthology_id(stem)
        return (key, "moved") if key is not None else None

    return _migrate_stems((acl.NAMESPACE, NAMESPACE), acl.NAMESPACE, _classify)


def _misfiled_anthology_id(stem: str) -> str | None:
    """The Anthology ID the router gives a stored stem, trying ``_`` as ``/``; else ``None``."""
    for candidate in _slash_candidates(stem):
        target = resolve_target(candidate)
        if target["namespace"] == acl.NAMESPACE:
            return target["canonical"]
    return None


def _carry_sections(
    src_namespace: str,
    src_stem: str,
    dst_namespace: str,
    dst_canonical: str,
    outcome: RefileOutcome,
) -> None:
    """Carry a re-filed markdown's section index to its new key; drop the old one if moved.

    Carried, not re-derived, so ``conversion_mode`` survives.
    """
    papers.rekey_sections(src_namespace, src_stem, dst_namespace, dst_canonical)
    if outcome == "moved":
        cache.invalidate(src_namespace, "sections", stems.sections_key_for_stem(src_stem))


def _place(path: Path, target: Path, outcome: RefileOutcome) -> bool:
    """Move or link *path* onto *target*; ``False`` for anything left where it is.

    Never overwrites and never raises — a skip is for the next run, and a
    filesystem without hard links takes that path. Shared by both re-filers, so
    the guard cannot hold in one and not the other.
    """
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


def _misrouted_arxiv_id(stem: str) -> tuple[str, RefileOutcome] | None:
    """The arXiv key a ``manual`` stem belongs under, and how to re-file it.

    Three candidates: a stem doesn't say which ``_`` were slashes. ``safe_stem``
    leaves a literal ``_`` alone, so ``is_arxiv_id`` cannot tell a restored
    slash from one — ``hep-th_9901001`` reads as both, and so does
    ``thesis_1234567``. Hence ``"linked"`` for a repair a label could have
    written, ``"moved"`` only for a stem that is exclusively arXiv's.
    Deliberately not ``corpus._filename_to_canonical``, whose anchored grammar
    cannot match the ``arXiv:`` prefix these stems carry.
    """
    names_arxiv = _ARXIV_MARKER in unquote(stem).lower()
    for repaired, recovered in enumerate(_slash_candidates(stem)):
        if arxiv.is_arxiv_id(recovered):
            exclusive = not repaired or names_arxiv
            return arxiv.canonical_arxiv_id(recovered), "moved" if exclusive else "linked"
    return None


def _traded_sources(
    raw_identifier: str, *, normalize: Callable[[str], str], prefix: str
) -> list[tuple[Target, RefileOutcome]]:
    """Candidate targets a non-DOI import may sit under, and how to re-file each.

    The caller's spelling first — each ``normalize`` takes an unbounded set of URL
    forms, so a URL key is reachable no other way — then the two a hand-written label
    plausibly takes. Deduped, order preserved.

    The outcome reuses ``is_pmid`` / ``is_work_id``'s two tiers rather than respelling
    them: a key still carrying an explicit marker moves, a bare id is linked.
    """
    bare = normalize(raw_identifier)

    sources: list[tuple[Target, RefileOutcome]] = []
    seen: set[str] = set()
    for spelling in (raw_identifier, f"{prefix}{bare}", bare):
        target = resolve_target(spelling)
        if target["canonical"] in seen:
            continue
        seen.add(target["canonical"])
        exclusive = normalize(target["canonical"]) != target["canonical"]
        sources.append((target, "moved" if exclusive else "linked"))
    return sources


def refile_pmid_stems(raw_identifier: str, doi: str) -> int:
    """Re-file an import filed under a PMID spelling onto the DOI stem readers use.

    The lazy counterpart of :func:`migrate_misrouted_arxiv`, and lazy of
    necessity: the destination is the paper's *DOI*, which only a network lookup
    knows, so no offline sweep could name it. Returns files re-filed; never
    raises. Caller holds the destination's ``papers.sections_lock``.

    The destination asks the router too — that DOI is usually another ``manual``
    stem, but ``10.1101/…`` is bioRxiv's and ``10.18653/v1/…`` the Anthology's.
    """
    return _refile_onto(
        _traded_sources(raw_identifier, normalize=openalex.normalize_pmid, prefix="pmid:"),
        resolve_target(doi),
    )


def refile_work_id_stems(raw_identifier: str, doi: str) -> int:
    """Re-file an import filed under an OpenAlex work ID onto its DOI stem.

    Lazy, like :func:`refile_pmid_stems`. A bare ``W…`` was a valid freeform label
    before it resolved, so an import under one orphans without this.
    """
    return _refile_onto(
        _traded_sources(raw_identifier, normalize=openalex.normalize_work_id, prefix="openalex:"),
        resolve_target(doi),
    )


def refile_pmcid_stems(raw_identifier: str, doi: str) -> int:
    """Re-file an import filed under a PMCID spelling onto its DOI stem.

    Lazy, like :func:`refile_pmid_stems`. Caller holds the destination's
    ``papers.sections_lock``.
    """
    return _refile_onto(
        _traded_sources(raw_identifier, normalize=openalex.normalize_pmcid, prefix="pmc:"),
        resolve_target(doi),
    )


def refile_hosted_doi_stems(doi: str, anthology_id: str) -> int:
    """Move an import filed under a hosted DOI onto its Anthology ID's stem.

    Lazy, like :func:`refile_pmid_stems`. Caller holds the destination's
    ``papers.sections_lock``.
    """
    return _refile_onto([(resolve_target(doi), "moved")], resolve_target(anthology_id))


def _refile_onto(sources: list[tuple[Target, RefileOutcome]], dest: Target) -> int:
    """Place each source's PDF and markdown on *dest*'s stems."""
    dest_markdown = stems.markdown_path(dest["namespace"], dest["canonical"])

    refiled = 0
    for src, outcome in sources:
        src_markdown = stems.markdown_path(src["namespace"], src["canonical"])
        refiled += _place(src["pdf_path"], dest["pdf_path"], outcome)

        if not _place(src_markdown, dest_markdown, outcome):
            continue
        refiled += 1
        _carry_sections(
            src["namespace"], src_markdown.stem, dest["namespace"], dest["canonical"], outcome
        )
    return refiled


# PDF storage


def _manual_pdf_path(canonical: str) -> Path:
    """PDF path in the manual namespace; folds first, like every provider's ``pdf_path``."""
    return stems.pdf_path(NAMESPACE, doinorm.canonical(canonical))


# Import argument checks — shared by both intake paths


def _identifier_error(identifier: str) -> dict[str, Any] | None:
    """Reject an identifier that normalizes to nothing — every blank shares one cache entry."""
    if not doinorm.normalize(identifier):
        return {
            "error": (
                f"Blank identifier: {identifier!r}. Pass the paper's DOI, arXiv ID, "
                "or a freeform label — it is the cache key the rest of the pipeline "
                "looks the file up by."
            )
        }
    return None


def _allowed_import_dirs() -> list[Path] | None:
    """Resolve ``IMPORT_ALLOWED_DIRS`` into canonical directories, or ``None`` if unset.

    Accepts an ``os.pathsep``-separated list (``:`` on POSIX, ``;`` on Windows).
    Re-read per call so tests and operators can change it without restarting.
    """
    raw = config.get("IMPORT_ALLOWED_DIRS")
    if not raw:
        return None
    dirs = [
        Path(part.strip()).expanduser().resolve() for part in raw.split(os.pathsep) if part.strip()
    ]
    return dirs or None


def _source_error(source: Path, file_path: str) -> dict[str, Any] | None:
    """Reject a disallowed, missing, or non-regular import source.

    The allowlist runs before ``exists()`` so a caller cannot probe whether a path
    outside ``IMPORT_ALLOWED_DIRS`` exists. ``source`` is already ``.resolve()``d,
    so symlinks pointing outside an allowed directory are rejected too.
    """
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
    return None


def _prepare_import(file_path: str, identifier: str) -> tuple[Path, Target] | dict[str, Any]:
    """Validate import arguments and resolve the source path and cache target."""
    if err := _identifier_error(identifier):
        return err
    source = Path(file_path).expanduser().resolve()
    if err := _source_error(source, file_path):
        return err
    return source, resolve_target(identifier)


def _markdown_import_response(
    namespace: str,
    canonical: str,
    md_path: Path,
    sections: list[dict[str, Any]],
    *,
    cached: bool,
) -> dict[str, Any]:
    """Shape the response for both fresh and cached markdown imports."""
    return {
        "identifier": canonical,
        "namespace": namespace,
        "markdown_path": str(md_path),
        "sections": sections,
        "cached": cached,
    }


# PDF import


def import_local_pdf(
    file_path: str, identifier: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Copy a local PDF into the cache, under the identifier's own namespace.

    Returns ``{identifier, namespace, path, size_bytes, cached}``, plus
    ``cascaded_invalidated`` when new bytes land (``existed or force_refresh``,
    dropping the derived markdown and sections), or ``{error}``. Caller holds
    ``papers.sections_lock`` for the routed ``(namespace, canonical)``.
    """
    prepared = _prepare_import(file_path, identifier)
    if isinstance(prepared, dict):
        return prepared
    source, target = prepared

    # Not artifact.is_usable_pdf: an unopenable source earns its own error.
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
        # cached_hit owns the stat, and the race it absorbs (download.md).
        hit = artifact.cached_hit(dest)
        if hit is not None:
            return {"identifier": canonical, "namespace": namespace, **hit}

    # Atomic: a crash mid-copy can't leave a half-written canonical PDF.
    try:
        atomic.copy(source, dest)
        # Inside the try: a concurrent unlink surfaces as this error, not an OSError.
        size_bytes = dest.stat().st_size
    except OSError as e:
        # cache.put's counter, so one row shows an operator any failed write.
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


# Markdown import


def import_markdown(
    file_path: str, identifier: str, *, force_refresh: bool = False
) -> dict[str, Any]:
    """Copy a local markdown file into the cache, skipping download and conversion.

    Returns ``{identifier, namespace, markdown_path, sections, cached}`` or
    ``{error}``. Caller holds ``papers.sections_lock``: this replaces the
    markdown / section-index pair ``convert_pdf`` mutates under it.
    """
    prepared = _prepare_import(file_path, identifier)
    if isinstance(prepared, dict):
        return prepared
    source, target = prepared

    namespace = target["namespace"]
    canonical = target["canonical"]
    md_path = stems.markdown_path(namespace, canonical)

    if not force_refresh and md_path.exists():
        return _cached_markdown(md_path, namespace, canonical, identifier)

    try:
        markdown = source.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        return {
            "error": (
                f"Could not decode {file_path} as UTF-8 ({e.reason} at byte {e.start}). "
                "Re-save the file as UTF-8 and retry."
            )
        }
    except OSError as e:
        return {"error": f"Could not read file {file_path}: {e}"}

    # Verbatim: ``_finalize_markdown``'s rewrites are wrong for a file whose links resolve.
    stored = papers.store_markdown_and_index(namespace, canonical, md_path, markdown, "imported")
    if "error" in stored:
        return stored

    return _markdown_import_response(
        namespace, canonical, md_path, stored["sections"], cached=False
    )


def _cached_markdown(
    md_path: Path, namespace: str, canonical: str, identifier: str
) -> dict[str, Any]:
    """Serve cached markdown, re-parsing rather than reading the index, which could disagree."""
    try:
        # Explicit UTF-8, as written: a locale-default read mis-decodes under LC_ALL=C.
        markdown = md_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        return {
            "error": (
                f"Cached markdown for {identifier!r} is not valid UTF-8 "
                f"({e.reason} at byte {e.start}) — the cache entry is "
                "corrupt. Re-import with force_refresh=True."
            )
        }
    except OSError as e:
        return {"error": f"Could not read cached markdown for {identifier!r}: {e}"}

    return _markdown_import_response(
        namespace, canonical, md_path, papers.parse_sections(markdown), cached=True
    )
