"""Paper tools: metadata / authors / abstract / bibtex / versions / updates / profiles."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NamedTuple

from pydantic import Field

from .. import routing
from ..app import (
    DOI,
    FORCE_REFRESH,
    PAGE,
    PAPER_ID,
    READ_ONLY_NETWORK_ANNOTATIONS,
    enrich_error,
    mcp,
    openalex_refresh_needed,
    page_bounds,
    prebatch_openalex_trades,
    resolve_doi_identifier,
    resolve_paper_identifier,
)
from ..bibtex import (
    generate_acl_bibtex,
    generate_arxiv_bibtex,
    generate_bibtex,
    generate_biorxiv_bibtex,
    generate_crossref_bibtex,
    generate_neurips_bibtex,
    generate_openreview_bibtex,
    generate_pmlr_bibtex,
)
from ..net import http
from ..providers import acl, arxiv, biorxiv, crossref, neurips, openalex, openreview, pmlr
from ..util import doinorm
from ..util.jsonshape import dict_list, unwrap_first
from .formatting import (
    PaperSource,
    authors_envelope,
    authors_page,
    format_author_profile,
    format_crossref_authors,
    format_institution_profile,
    format_metadata_by_source,
    format_openalex_authors,
    format_openalex_via_preprint,
    format_openreview_authors,
)

FALLBACK_CROSSREF = Annotated[
    bool,
    Field(description="On a definitive OpenAlex 404 for a DOI, fall back to Crossref."),
]


def _unknown_identifier_error(identifier: str) -> dict[str, Any]:
    """Return an error dict for identifiers that don't resolve to any provider."""
    return {
        "error": (
            f"Cannot resolve paper provider for identifier: {identifier!r}. "
            "Use an arXiv ID (e.g. 2301.00001), an ACL Anthology ID (e.g. P16-1160), "
            "an OpenReview ID (e.g. openreview:sGpCzsfd1K), "
            "a DOI (e.g. 10.1038/...), or call search_arxiv / "
            "search_openreview / search_crossref_by_title to find one."
        ),
    }


_METADATA_HINT_BY_SOURCE: dict[routing.MetadataSource, str] = {
    "arxiv": "Check the arXiv ID format (e.g. 2301.00001) or use search_arxiv.",
    "biorxiv": "Check the DOI format (10.1101/...) or use search_crossref_by_title.",
    "acl_anthology": "Check the Anthology ID on aclanthology.org (e.g. P16-1160, 2023.acl-long.1).",
    "openreview": (
        "Check the OpenReview ID (openreview:<id> or openreview.net/forum?id=<id>), "
        "verify OPENREVIEW_USERNAME/OPENREVIEW_PASSWORD, or use search_openreview."
    ),
    "pmlr": "Check the PMLR ID (pmlr:v235/huh24a or proceedings.mlr.press URL) or use search_pmlr.",
    "neurips": (
        "Check the NeurIPS ID (neurips:<year>/<hash> or proceedings.neurips.cc URL) "
        "or use search_neurips."
    ),
    "openalex": "Check the DOI format or use search_crossref_by_title to find the correct DOI.",
}

_BIBTEX_GENERATORS: dict[PaperSource, Callable[[dict[str, Any]], str]] = {
    "arxiv": generate_arxiv_bibtex,
    "biorxiv": generate_biorxiv_bibtex,
    "acl_anthology": generate_acl_bibtex,
    "openreview": generate_openreview_bibtex,
    "pmlr": generate_pmlr_bibtex,
    "neurips": generate_neurips_bibtex,
    "openalex": generate_bibtex,
    "crossref": lambda cr: generate_crossref_bibtex(cr, year=crossref.work_date(cr)[0]),
}


async def _fetch_resolved(
    source: routing.MetadataSource,
    canonical_id: str,
    routed: str,
    *,
    force_refresh: bool,
) -> tuple[routing.MetadataSource, str, dict[str, Any]]:
    """Fetch a raw provider object for an already-routed ``(source, canonical_id)``."""
    if source in ("arxiv", "biorxiv"):
        fetcher = arxiv.get_paper if source == "arxiv" else biorxiv.get_paper
        obj = await fetcher(routed, force_refresh=force_refresh)
        source, obj = await _openalex_outage_fallback(
            source, canonical_id, obj, force_refresh=force_refresh
        )
    elif source == "acl_anthology":
        obj = await acl.get_paper(routed, force_refresh=force_refresh)
    elif source == "openreview":
        obj = await openreview.get_note(routed, force_refresh=force_refresh)
    elif source == "pmlr":
        obj = await pmlr.get_paper(routed, force_refresh=force_refresh)
    elif source == "neurips":
        obj = await neurips.get_paper(routed, force_refresh=force_refresh)
    else:
        obj = await openalex.get_work(routed, force_refresh=force_refresh)
    return source, canonical_id, obj


async def _fetch_source(
    identifier: str, *, force_refresh: bool = False
) -> tuple[routing.MetadataSource | None, str | None, dict[str, Any]]:
    """Trade *identifier*, route to its provider, and return ``(source, canonical_id, obj)``.

    Returns ``(None, None, error)`` on resolution failure; provider errors are kept
    un-enriched so callers can inspect flags like ``not_found`` before enriching.
    """
    routed, pmid_error = await resolve_paper_identifier(identifier, force_refresh=force_refresh)
    if pmid_error is not None:
        return None, None, pmid_error

    source, canonical_id = routing.resolve_metadata(routed)
    if source is None or canonical_id is None:
        return None, None, _unknown_identifier_error(routed)

    effective_refresh = (
        openalex_refresh_needed(identifier, routed, force_refresh=force_refresh)
        if source == "openalex"
        else force_refresh
    )
    return await _fetch_resolved(source, canonical_id, routed, force_refresh=effective_refresh)


def _arxiv_published_doi(paper: dict[str, Any]) -> str | None:
    """The journal DOI an arXiv author recorded; the first, when they listed several."""
    raw = paper.get("doi")
    tokens = raw.split() if isinstance(raw, str) else []
    return tokens[0] if tokens else None


async def _follow_published(
    source: routing.MetadataSource,
    canonical_id: str | None,
    obj: dict[str, Any],
    *,
    force_refresh: bool,
) -> dict[str, Any] | None:
    """OpenAlex's record for a preprint's journal version, else the preprint's own, or ``None``."""
    if source == "biorxiv":
        raw_doi = obj.get("published_doi")
        published_doi = raw_doi if isinstance(raw_doi, str) and raw_doi else None
        preprint_key, preprint_val = "preprint_doi", obj.get("doi")
    else:
        published_doi = _arxiv_published_doi(obj)
        preprint_key, preprint_val = "preprint_arxiv_id", arxiv.id_from_entry(obj)
    if published_doi is None:
        return None

    work = await openalex.get_work(published_doi, force_refresh=force_refresh)
    if "error" not in work:
        return format_openalex_via_preprint(
            work,
            openalex.canonical_doi(published_doi),
            source=f"openalex_via_{source}",
            preprint_key=preprint_key,
            preprint=preprint_val,
        )
    result = {**format_metadata_by_source(source, obj, canonical_id), "followed_published": False}
    if work.get("retryable") is True:
        result["published_lookup_retryable"] = True
    return result


async def _crossref_fallback(
    source: routing.MetadataSource,
    canonical_id: str | None,
    obj: dict[str, Any],
    *,
    fallback_crossref: bool,
    force_refresh: bool,
) -> tuple[dict[str, Any] | None, bool]:
    """Fall back to Crossref on an opt-in OpenAlex 404 for a DOI.

    Returns ``(work, False)`` on a hit, or ``(None, retryable)`` otherwise.
    """
    if not (
        fallback_crossref
        and source == "openalex"
        and canonical_id
        and doinorm.looks_like_doi(canonical_id)
        and obj.get("not_found")
    ):
        return None, False
    cr = await crossref.get_work(canonical_id, force_refresh=force_refresh)
    if "error" not in cr:
        return cr, False
    return None, cr.get("retryable") is True


def _is_upstream_transient(obj: dict[str, Any]) -> bool:
    """Whether a provider error is an upstream-transient failure (not a local refusal)."""
    return (
        obj.get("retryable") is True
        and not obj.get("backpressure")
        and not obj.get("quota_exhausted")
    )


def _arxiv_datacite_doi(arxiv_id: str) -> str:
    """DataCite DOI for an arXiv ID, with any version suffix stripped."""
    return f"{arxiv.ARXIV_DOI_PREFIX}{arxiv.base_arxiv_id(arxiv_id)}"


async def _openalex_outage_fallback(
    source: routing.MetadataSource,
    canonical_id: str,
    obj: dict[str, Any],
    *,
    force_refresh: bool,
) -> tuple[routing.MetadataSource, dict[str, Any]]:
    """Fall back to OpenAlex when a preprint provider fails transiently.

    Returns ``("openalex", tagged_work)`` on a hit, else ``(source, obj)`` with
    ``openalex_fallback_retryable: True`` when OpenAlex also failed transiently.
    """
    lookup_id = _arxiv_datacite_doi(canonical_id) if source == "arxiv" else canonical_id
    if not (lookup_id and _is_upstream_transient(obj)):
        return source, obj
    work = await openalex.get_work(lookup_id, force_refresh=force_refresh)
    if "error" not in work:
        return "openalex", {**work, f"{source}_unavailable": True}
    if work.get("retryable") is True:
        return source, {**obj, "openalex_fallback_retryable": True}
    return source, obj


def _flag_fallback(result: dict[str, Any], obj: dict[str, Any]) -> dict[str, Any]:
    """Copy ``biorxiv_unavailable`` / ``arxiv_unavailable`` onto a tool response."""
    for flag in ("biorxiv_unavailable", "arxiv_unavailable"):
        if obj.get(flag) is True:
            result[flag] = True
    return result


def _provider_error(
    obj: dict[str, Any], source: routing.MetadataSource, *, crossref_retryable: bool
) -> dict[str, Any]:
    """A provider error with its per-source hint, plus the fallback's own verdict."""
    result = enrich_error(obj, _METADATA_HINT_BY_SOURCE[source])
    if crossref_retryable:
        result["crossref_fallback_retryable"] = True
    return result


async def _finish_paper_dispatch(
    source: routing.MetadataSource,
    canonical_id: str | None,
    obj: dict[str, Any],
    *,
    force_refresh: bool,
    fallback_crossref: bool,
    on_source: Callable[[PaperSource, str | None, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Run Crossref fallback, error enrichment, and formatting for a fetched paper."""
    cr, cr_retryable = await _crossref_fallback(
        source, canonical_id, obj, fallback_crossref=fallback_crossref, force_refresh=force_refresh
    )
    if cr is not None:
        return on_source("crossref", canonical_id, cr)
    if "error" in obj:
        return _provider_error(obj, source, crossref_retryable=cr_retryable)
    return _flag_fallback(on_source(source, canonical_id, obj), obj)


async def _dispatch_paper_tool(
    identifier: str,
    *,
    force_refresh: bool,
    fallback_crossref: bool,
    on_source: Callable[[PaperSource, str | None, dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Shared fetch, Crossref-fallback, and error-enrichment pipeline for paper tools."""
    source, canonical_id, obj = await _fetch_source(identifier, force_refresh=force_refresh)
    if source is None:
        return obj
    return await _finish_paper_dispatch(
        source,
        canonical_id,
        obj,
        force_refresh=force_refresh,
        fallback_crossref=fallback_crossref,
        on_source=on_source,
    )


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_metadata(
    identifier: PAPER_ID,
    follow_published: Annotated[
        bool,
        Field(
            description="For arXiv/bioRxiv preprints, follow to OpenAlex's journal version when known."
        ),
    ] = False,
    force_refresh: FORCE_REFRESH = False,
    fallback_crossref: FALLBACK_CROSSREF = False,
) -> dict[str, Any]:
    """Get core metadata for a paper, auto-routed by identifier shape.

    Returns ``{_source, _canonical_id, ...provider-native fields}`` across arXiv,
    bioRxiv/medRxiv, ACL Anthology, OpenAlex, and (with ``fallback_crossref`` on
    OpenAlex 404) Crossref. ``follow_published=True`` chains arXiv/bioRxiv
    preprints to OpenAlex's journal version (``_source: openalex_via_*``).
    Transient arXiv/bioRxiv outages automatically fall back to OpenAlex with
    ``arxiv_unavailable: true`` / ``biorxiv_unavailable: true``. Use
    ``get_papers_metadata`` for batches.
    """
    source, canonical_id, obj = await _fetch_source(identifier, force_refresh=force_refresh)
    if source is None:
        return obj

    if (
        follow_published
        and source in ("biorxiv", "arxiv")
        and "error" not in obj
        and (
            followed := await _follow_published(
                source, canonical_id, obj, force_refresh=force_refresh
            )
        )
        is not None
    ):
        return followed

    return await _finish_paper_dispatch(
        source,
        canonical_id,
        obj,
        force_refresh=force_refresh,
        fallback_crossref=fallback_crossref,
        on_source=lambda s, cid, o: format_metadata_by_source(s, o, cid),
    )


def _versions_envelope(
    source: str,
    canonical_id: str,
    record: dict[str, Any],
    *,
    extra: dict[str, Any],
) -> dict[str, Any]:
    versions = dict_list(record.get("versions"))
    return {
        "_source": source,
        "_canonical_id": canonical_id,
        **extra,
        "submitter": record.get("submitter"),
        "license": record.get("license"),
        "versions": versions,
        "version_count": len(versions),
    }


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_versions(
    identifier: Annotated[
        str,
        Field(
            description="Preprint identifier: an arXiv ID (bare like 2301.00001 or "
            "hep-th/9901001, arXiv:-prefixed, or an arxiv.org URL) or a "
            "bioRxiv/medRxiv DOI (10.1101/...). Other shapes (including PMIDs and "
            "OpenAlex work IDs) are refused locally without a network request."
        ),
    ],
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Get a preprint's license and revision history (arXiv ID or bioRxiv/medRxiv DOI only).

    Returns ``{_source, _canonical_id, submitter, license, versions, version_count}``
    (oldest first). Non-preprint shapes (including PMIDs/OpenAlex work IDs) are
    refused locally without a request — resolve via ``get_paper_metadata`` first.
    """
    source: routing.MetadataSource
    if biorxiv.is_biorxiv_doi(identifier):
        source = "biorxiv"
        canonical_id = biorxiv.canonical_key(identifier)
        record = await biorxiv.get_paper(identifier, force_refresh=force_refresh)
        extra = {"doi": record.get("doi"), "server": record.get("server")}
    elif arxiv.is_arxiv_id(identifier):
        source = "arxiv"
        canonical_id = arxiv.base_arxiv_id(identifier)
        record = await arxiv.get_versions(identifier, force_refresh=force_refresh)
        extra = {"arxiv_id": record.get("arxiv_id")}
    else:
        return {
            **http.not_found(f"Not an arXiv ID or bioRxiv/medRxiv DOI: {identifier!r}."),
            "suggestion": "Pass the preprint's arXiv ID or 10.1101 DOI; find it with "
            "get_paper_metadata or search_arxiv. A PMID or OpenAlex work ID is not "
            "traded here — resolve it with get_paper_metadata first.",
        }

    if "error" in record:
        return enrich_error(record, _METADATA_HINT_BY_SOURCE[source])
    return _versions_envelope(source, canonical_id, record, extra=extra)


_REVIEW_TEXT_KEYS = ("summary", "strengths", "weaknesses", "questions")


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_reviews(
    identifier: Annotated[
        str,
        Field(
            description="OpenReview identifier: openreview:<id> or an "
            "openreview.net/{forum,pdf}?id=<id> URL. Other shapes are refused "
            "locally without a network request."
        ),
    ],
    include_text: Annotated[
        bool,
        Field(
            description="Include full review text (summary/strengths/weaknesses/questions) "
            "and meta_review prose. Default False returns scores, decision, and thread counts only."
        ),
    ] = False,
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Get OpenReview decision, review scores, and thread counts for a forum.

    Returns ``{_source, _canonical_id, openreview_id, url, decision,
    has_meta_review, review_count, reviews, rebuttal_count, comment_count}``
    (plus ``meta_review`` and per-review ``summary``/``strengths``/``weaknesses``/
    ``questions`` when ``include_text=True``). Requires ``OPENREVIEW_USERNAME``
    and ``OPENREVIEW_PASSWORD``. Non-OpenReview IDs are refused locally — find
    the forum ID with ``search_openreview`` first.
    """
    if not openreview.is_openreview_id(identifier):
        return {
            **http.not_found(f"Not an OpenReview identifier: {identifier!r}."),
            "suggestion": (
                "Pass openreview:<id> or an openreview.net/forum?id=<id> URL; "
                "find it with search_openreview first."
            ),
        }

    canonical_id = openreview.canonical_key(identifier)
    record = await openreview.get_forum_reviews(identifier, force_refresh=force_refresh)
    if "error" in record:
        return enrich_error(record, _METADATA_HINT_BY_SOURCE["openreview"])

    reviews = dict_list(record.get("reviews"))
    if not include_text:
        reviews = [{k: v for k, v in rev.items() if k not in _REVIEW_TEXT_KEYS} for rev in reviews]

    result: dict[str, Any] = {
        "_source": "openreview",
        "_canonical_id": canonical_id,
        "openreview_id": record.get("openreview_id"),
        "url": record.get("url"),
        "decision": record.get("decision"),
        "has_meta_review": bool(record.get("meta_review")),
        "review_count": len(reviews),
        "reviews": reviews,
        "rebuttal_count": record.get("rebuttal_count", 0),
        "comment_count": record.get("comment_count", 0),
    }
    if include_text:
        result["meta_review"] = record.get("meta_review")
    return result


class _BatchPlan(NamedTuple):
    """Per-provider batch fetch leg and pending ``(slot, routed_id, input)`` tuples."""

    source: routing.MetadataSource
    fetch: Callable[[list[str]], Awaitable[dict[str, dict[str, Any]]]]
    canonical: Callable[[str], str]
    missing: Callable[[str], str]
    pending: list[tuple[int, str, str]]  # (slot, routed id, caller's input)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_papers_metadata(
    identifiers: Annotated[
        list[str],
        Field(
            description=(
                "List of paper identifiers (arXiv IDs, ACL Anthology IDs, DOIs, "
                "PMIDs, OpenAlex work IDs). Mixed "
                "sources are fine; each is dispatched to the right "
                "provider. Cap 100 per call to keep responses bounded — "
                "for larger sets, page through in batches."
            ),
            min_length=1,
            max_length=100,
        ),
    ],
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Batch metadata fetch (cap 100) — same payload as ``get_paper_metadata`` plus ``_input``.

    Batches uncached OpenAlex DOIs/PMIDs/work IDs and arXiv IDs, warms singleton
    caches, and preserves input order with per-item errors. Does not support
    ``follow_published``.
    """
    n = len(identifiers)
    results: list[dict[str, Any] | None] = [None] * n

    singleton_tasks: list[asyncio.Task[None]] = []
    plans = (
        _BatchPlan(
            "openalex",
            lambda ids: openalex.get_works_batch(ids, force_refresh=force_refresh),
            openalex.canonical_doi,
            lambda routed: f"No work found for DOI: {routed}",
            [],
        ),
        _BatchPlan(
            "arxiv",
            lambda ids: arxiv.get_papers_batch(ids, force_refresh=force_refresh),
            arxiv.canonical_arxiv_id,
            lambda routed: f"No paper found for arXiv ID: {routed}",
            [],
        ),
    )
    by_source = {plan.source: plan for plan in plans}

    def _format_slot(
        source: routing.MetadataSource,
        canonical: str | None,
        obj: dict[str, Any],
        ident: str,
    ) -> dict[str, Any]:
        # Copy before enriching: duplicate inputs share the same batch dict.
        if "error" in obj:
            return {"_input": ident, **enrich_error(dict(obj), _METADATA_HINT_BY_SOURCE[source])}
        formatted = _flag_fallback(format_metadata_by_source(source, obj, canonical), obj)
        formatted["_input"] = ident
        return formatted

    singleton_sem = asyncio.Semaphore(2)

    async def _singleton_one(
        slot: int,
        source: routing.MetadataSource,
        canonical: str,
        routed: str,
        ident: str,
    ) -> None:
        async with singleton_sem:
            sub_refresh = force_refresh and not openalex.is_work_id(routed)
            final_source, final_canonical, obj = await _fetch_resolved(
                source, canonical, routed, force_refresh=sub_refresh
            )
        results[slot] = _format_slot(final_source, final_canonical, obj, ident)

    prebatched_idents = await prebatch_openalex_trades(identifiers, force_refresh=force_refresh)

    resolve_sem = asyncio.Semaphore(4)

    async def _resolve_one(ident: str) -> tuple[str, dict[str, Any] | None]:
        async with resolve_sem:
            return await resolve_paper_identifier(
                ident, force_refresh=force_refresh and ident not in prebatched_idents
            )

    # Resolve first so non-DOI IDs (PMID/PMCID/work ID) trade before shape-based routing.
    resolved = await asyncio.gather(*(_resolve_one(ident) for ident in identifiers))

    for i, (ident, (routed, pmid_error)) in enumerate(zip(identifiers, resolved, strict=True)):
        if pmid_error is not None:
            results[i] = {"_input": ident, **pmid_error}
            continue
        source, canonical = routing.resolve_metadata(routed)
        plan = (
            by_source.get(source)
            if source is not None and not openalex.is_work_id(routed)
            else None
        )
        if plan is not None:
            plan.pending.append((i, routed, ident))
        elif (
            source in ("biorxiv", "acl_anthology", "openreview", "pmlr", "neurips", "openalex")
            and canonical is not None
        ):
            singleton_tasks.append(
                asyncio.create_task(_singleton_one(i, source, canonical, routed, ident))
            )
        else:
            results[i] = {"_input": ident, **_unknown_identifier_error(ident)}

    async def _run_batch(plan: _BatchPlan) -> None:
        if not plan.pending:
            return
        batch = await plan.fetch([routed for _, routed, _ in plan.pending])
        fallback_slots: list[tuple[int, str, str, dict[str, Any]]] = []
        for slot, routed, ident in plan.pending:
            canonical = plan.canonical(routed)
            obj = batch.get(canonical)
            entry = obj if obj is not None else {"error": plan.missing(routed)}
            if plan.source == "arxiv" and "error" in entry and _is_upstream_transient(entry):
                fallback_slots.append((slot, canonical, ident, entry))
                continue
            results[slot] = _format_slot(plan.source, canonical, entry, ident)

        if fallback_slots:

            async def _fallback_one(
                slot: int, canonical: str, ident: str, err: dict[str, Any]
            ) -> None:
                async with singleton_sem:
                    final_source, entry = await _openalex_outage_fallback(
                        "arxiv", canonical, err, force_refresh=force_refresh
                    )
                results[slot] = _format_slot(final_source, canonical, entry, ident)

            await asyncio.gather(
                *(
                    _fallback_one(slot, canonical, ident, err)
                    for slot, canonical, ident, err in fallback_slots
                )
            )

    await asyncio.gather(*singleton_tasks, *(_run_batch(plan) for plan in plans))

    return {
        "count": n,
        "papers": [
            r
            if r is not None
            else {"_input": ident, "error": "Internal: no result produced for this identifier."}
            for ident, r in zip(identifiers, results, strict=True)
        ],
    }


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_authors(
    identifier: PAPER_ID,
    page: PAGE = 1,
    page_size: Annotated[int, Field(description="Authors per page.", ge=1, le=25)] = 25,
    force_refresh: FORCE_REFRESH = False,
    fallback_crossref: FALLBACK_CROSSREF = False,
) -> dict[str, Any]:
    """Get a page of the author list, auto-routed by identifier shape (in-memory paging).

    Returns ``{_source, _canonical_id, author_count, page, page_size, has_more,
    authors, page_institutions, page_institution_count}``. OpenAlex rows carry
    ``openalex_id`` (chain into ``get_author``), ``position``, ``is_corresponding``,
    and ``institutions``; bioRxiv carries ``author_corresponding`` fields.
    """
    start, end = page_bounds(page, page_size)

    def _on_source(
        source: PaperSource, canonical_id: str | None, obj: dict[str, Any]
    ) -> dict[str, Any]:
        if source == "crossref":
            page_slice = format_crossref_authors(obj, start, end)
        elif source == "openalex":
            page_slice = format_openalex_authors(obj, start, end)
        elif source == "openreview":
            page_slice = format_openreview_authors(obj, start, end)
        else:
            page_slice = authors_page(dict_list(obj.get("authors")), start, end)
        result = authors_envelope(source, canonical_id, page, page_size, end, page_slice)
        if source == "biorxiv":
            result["author_corresponding"] = obj.get("author_corresponding")
            result["author_corresponding_institution"] = obj.get("author_corresponding_institution")
        return result

    return await _dispatch_paper_tool(
        identifier,
        force_refresh=force_refresh,
        fallback_crossref=fallback_crossref,
        on_source=_on_source,
    )


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_abstract(
    identifier: PAPER_ID,
    force_refresh: FORCE_REFRESH = False,
    fallback_crossref: FALLBACK_CROSSREF = False,
) -> dict[str, Any]:
    """Get a paper's plain-text abstract, auto-routed by identifier shape.

    Returns ``{_source, _canonical_id, title, abstract}`` (``abstract`` is null
    when unavailable).
    """

    def _on_source(
        source: PaperSource, canonical_id: str | None, obj: dict[str, Any]
    ) -> dict[str, Any]:
        if source == "crossref":
            title = unwrap_first(obj.get("title"))
            abstract = crossref.abstract_text(obj)
        else:
            title = obj.get("title")
            if source == "arxiv":
                abstract = obj.get("summary")
            elif source in ("biorxiv", "acl_anthology", "openreview", "pmlr", "neurips"):
                abstract = obj.get("abstract")
            else:
                abstract = openalex.reconstruct_abstract(obj.get("abstract_inverted_index")) or None
        return {
            "_source": source,
            "_canonical_id": canonical_id,
            "title": title,
            "abstract": abstract,
        }

    return await _dispatch_paper_tool(
        identifier,
        force_refresh=force_refresh,
        fallback_crossref=fallback_crossref,
        on_source=_on_source,
    )


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_bibtex(
    identifier: PAPER_ID,
    force_refresh: FORCE_REFRESH = False,
    fallback_crossref: FALLBACK_CROSSREF = False,
) -> dict[str, Any]:
    """Generate a ready-to-paste BibTeX entry, auto-routed by identifier shape.

    Returns ``{_source, _canonical_id, bibtex}``.
    """
    return await _dispatch_paper_tool(
        identifier,
        force_refresh=force_refresh,
        fallback_crossref=fallback_crossref,
        on_source=lambda source, cid, obj: {
            "_source": source,
            "_canonical_id": cid,
            "bibtex": _BIBTEX_GENERATORS[source](obj),
        },
    )


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_author(
    author_id: Annotated[
        str, Field(description="OpenAlex author ID (A...) or ORCID (bare, orcid:, or URL).")
    ],
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Fetch an author's OpenAlex profile (chain from ``get_paper_authors`` or ``search_authors``).

    Returns ``{name, openalex_id, orcid, works_count, cited_by_count, h_index,
    i10_index, current_institutions, top_topics, affiliations}``.
    """
    author = await openalex.get_author(author_id, force_refresh=force_refresh)
    if "error" in author:
        return enrich_error(
            author,
            "Use an OpenAlex author ID (from get_paper_authors or search_authors), "
            "or an ORCID in any spelling.",
        )

    return format_author_profile(author)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_institution(
    institution_id: Annotated[
        str, Field(description="OpenAlex institution ID (I...) or ROR (bare, ror:, or URL).")
    ],
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Fetch an institution's OpenAlex profile (chain from ``autocomplete_openalex``).

    Returns ``{name, openalex_id, ror, country_code, type, homepage_url,
    works_count, cited_by_count, h_index, i10_index, city, region,
    alternative_names, parent_institutions}``.
    """
    institution = await openalex.get_institution(institution_id, force_refresh=force_refresh)
    if "error" in institution:
        return enrich_error(
            institution,
            "Use an OpenAlex institution ID (from autocomplete_openalex or "
            "get_paper_authors), or a ROR in any spelling.",
        )

    return format_institution_profile(institution)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_paper_updates(doi: DOI, force_refresh: FORCE_REFRESH = False) -> dict[str, Any]:
    """Check a Crossref DOI for retraction/correction notices and preprint relations.

    Returns ``{doi, retracted, updates, relations}``. ``retracted`` covers
    retraction/withdrawal/removal; scan ``updates`` for corrections/expressions
    of concern. ``retracted: false`` means Crossref lists no notice, not a clean
    bill of health.
    """
    doi, bad = await resolve_doi_identifier(
        doi, subject="Crossref update notices", force_refresh=force_refresh
    )
    if bad is not None:
        return bad

    work = await crossref.get_work(doi, force_refresh=force_refresh)
    if "error" in work:
        return enrich_error(
            work,
            "Check the DOI, or use search_crossref_by_title to find the right one. "
            "Only Crossref-registered DOIs carry update notices.",
        )

    updates = []
    for update in crossref.updates(work):
        year, date = crossref.work_date({"issued": update.pop("updated")})
        updates.append({**update, "year": year, "date": date})

    return {
        "doi": doi,
        "retracted": any(crossref.retracts(u["type"]) for u in updates),
        "updates": updates,
        "relations": crossref.relations(work),
    }
