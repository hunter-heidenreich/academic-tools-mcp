"""Central identifier routing: map any identifier to its cache target or metadata source.

Every provider claims its own identifier shapes (arXiv, ACL Anthology, bioRxiv/medRxiv).
Anything no provider claims falls back to the ``manual`` cache namespace.
``resolve_target`` is pure and synchronous; ``resolve_metadata_source`` derives from it
so storage and metadata routing cannot disagree.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Literal, NamedTuple, TypedDict

from .providers import acl, arxiv, biorxiv, openalex
from .store import stems
from .util import doinorm

# On-disk cache namespace for identifiers no provider claims. Kept as "manual"
# so existing `.cache/manual/` trees stay valid across module renames.
NAMESPACE = "manual"

MetadataSource = Literal["arxiv", "biorxiv", "acl_anthology", "openalex"]


class Target(TypedDict):
    """Where an identifier's PDF and markdown belong."""

    namespace: str
    canonical: str
    pdf_path: Path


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
        pdf_path=stems.pdf_path(NAMESPACE, canonical),
    )


_METADATA_SOURCE_BY_NAMESPACE: dict[str, MetadataSource] = {
    arxiv.NAMESPACE: "arxiv",
    biorxiv.NAMESPACE: "biorxiv",
    acl.NAMESPACE: "acl_anthology",
}


def resolve_metadata(identifier: str) -> tuple[MetadataSource, str] | tuple[None, None]:
    """Detect ``(metadata_source, canonical_id)`` for *identifier*, or ``(None, None)``.

    Derived from :func:`resolve_target`, not a second pass over the shapes, so
    storage and metadata routing cannot disagree; only the ``manual`` fallback
    re-tests its key.
    """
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
