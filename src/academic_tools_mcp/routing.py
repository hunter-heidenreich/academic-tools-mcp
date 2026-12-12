"""Central identifier routing: map any identifier to its cache target or metadata source."""

from collections.abc import Callable
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

from .providers import acl, arxiv, biorxiv, neurips, openalex, openreview, pmlr
from .store import stems
from .util import doinorm

# On-disk fallback namespace for unclaimed identifiers (kept as "manual" for cache compatibility).
NAMESPACE = "manual"

MetadataSource = Literal[
    "arxiv", "biorxiv", "acl_anthology", "openreview", "pmlr", "neurips", "openalex"
]


class Target(TypedDict):
    """Where an identifier's PDF and markdown belong."""

    namespace: str
    canonical: str
    pdf_path: Path


class _Route(NamedTuple):
    """One provider's claim on an identifier, and where it files it."""

    claims: Callable[[str], bool]
    namespace: str
    source: MetadataSource
    canonical_key: Callable[[str], str]
    pdf_path: Callable[[str], Path]


# Ordered: an arXiv id is not a DOI, an ACL DOI is, so the generic fallback comes last.
_ROUTES = (
    _Route(arxiv.is_arxiv_id, arxiv.NAMESPACE, "arxiv", arxiv.canonical_arxiv_id, arxiv.pdf_path),
    _Route(acl.is_anthology_id, acl.NAMESPACE, "acl_anthology", acl.canonical_key, acl.pdf_path),
    _Route(
        biorxiv.is_biorxiv_doi,
        biorxiv.NAMESPACE,
        "biorxiv",
        biorxiv.canonical_key,
        biorxiv.pdf_path,
    ),
    _Route(
        openreview.is_openreview_id,
        openreview.NAMESPACE,
        "openreview",
        openreview.canonical_key,
        openreview.pdf_path,
    ),
    _Route(pmlr.is_pmlr_id, pmlr.NAMESPACE, "pmlr", pmlr.canonical_key, pmlr.pdf_path),
    _Route(
        neurips.is_neurips_id, neurips.NAMESPACE, "neurips", neurips.canonical_key, neurips.pdf_path
    ),
)


def resolve_target(identifier: str) -> Target:
    """Resolve *identifier* to its provider namespace, canonical key, and PDF path (fallback: ``manual``)."""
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
        pdf_path=stems.pdf_path(NAMESPACE, canonical),
    )


_METADATA_SOURCE_BY_NAMESPACE: dict[str, MetadataSource] = {
    route.namespace: route.source for route in _ROUTES
}


def resolve_metadata(identifier: str) -> tuple[MetadataSource, str] | tuple[None, None]:
    """Derive ``(metadata_source, canonical_id)`` for *identifier* via :func:`resolve_target`, or ``(None, None)``."""
    target = resolve_target(identifier)

    if source := _METADATA_SOURCE_BY_NAMESPACE.get(target["namespace"]):
        return source, target["canonical"]

    if doinorm.looks_like_doi(target["canonical"]):
        return "openalex", target["canonical"]
    if openalex.is_work_id(identifier):
        return "openalex", openalex.canonical_work_id(identifier)
    return None, None


def resolve_metadata_source(identifier: str) -> MetadataSource | None:
    """Detect which provider should serve *metadata* for *identifier*, or ``None``."""
    return resolve_metadata(identifier)[0]
