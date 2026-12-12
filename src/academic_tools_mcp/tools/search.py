"""Search tools: arXiv / Crossref / OpenAlex / in-paper / cached corpus."""

import asyncio
import sqlite3
from typing import Annotated, Any

from pydantic import Field

from .. import corpus, papers
from ..app import (
    CACHE_SEARCH_NAMESPACE,
    FORCE_REFRESH,
    PAGE,
    PAPER_ID,
    READ_ONLY_LOCAL_ANNOTATIONS,
    READ_ONLY_NETWORK_ANNOTATIONS,
    enrich_error,
    mcp,
    page_bounds,
    read_markdown,
)
from ..providers import arxiv, crossref, neurips, openalex, openreview, pmlr
from ..util.jsonshape import as_dict, dict_list, non_empty_str, str_list, unwrap_first
from .formatting import format_openalex_work_triage, institution_names

SEARCH_YEAR_MIN = 1000
SEARCH_YEAR_MAX = 2100


def _first_author_name(paper: dict[str, Any]) -> str | None:
    """The first arXiv author's name, or None when the entry lists none."""
    authors = dict_list(paper.get("authors"))
    return authors[0].get("name") if authors else None


def _crossref_first_author(authors: list[dict[str, Any]]) -> str | None:
    """The first Crossref author's name, falling back to a given-only or consortium name."""
    return next(
        (
            name
            for a in authors
            if (name := crossref.author_name(a) or non_empty_str(a.get("given")))
        ),
        None,
    )


def _published_year(paper: dict[str, Any]) -> int | None:
    """Extract the leading 4-digit year from an arXiv entry's ``published`` timestamp, or ``None``."""
    published = paper.get("published")
    if not isinstance(published, str) or len(published) < 4:
        return None
    return int(published[:4]) if published[:4].isdecimal() else None


def _arxiv_search_suggestion(result: dict[str, Any]) -> str:
    """Recovery advice for a failed arXiv search, one per cause."""
    if result.get("beyond_window"):
        return (
            "Narrow the query instead of paging further — add a cat: prefix or a "
            "submittedDate range, or sort by 'submitted' and split by date."
        )
    if result.get("retryable") is False:
        return (
            "Rewrite the query — arXiv rejected this one. Check the field "
            "prefixes (ti:/au:/abs:/cat:) and the AND/OR/ANDNOT operators."
        )
    return "Refine the query or retry if arXiv is temporarily unavailable."


def _max_results_field(cap: int) -> Any:
    return Field(description=f"Maximum results to return (1-{cap}).", ge=1, le=cap)


def _year_field(description: str) -> Any:
    return Field(description=description, ge=SEARCH_YEAR_MIN, le=SEARCH_YEAR_MAX)


def _search_envelope(response: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
    """Uniform ``{total_results, result_count, results}`` search triage envelope."""
    return {
        "total_results": response.get("total_results") or 0,
        "result_count": len(results),
        "results": results,
    }


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_arxiv(
    query: Annotated[
        str,
        Field(
            description="arXiv search query. Supports field prefixes: "
            "ti: (title), au: (author), abs: (abstract), cat: (category). "
            "Boolean operators: AND, OR, ANDNOT. "
            "Date range: submittedDate:[YYYYMMDDTTTT TO YYYYMMDDTTTT] (GMT). "
            "Example: 'ti:attention AND au:vaswani AND "
            "submittedDate:[201701010000 TO 201712312359]'"
        ),
    ],
    max_results: Annotated[int, _max_results_field(arxiv.MAX_SEARCH_RESULTS)] = 10,
    page: PAGE = 1,
    sort_by: Annotated[
        arxiv.SearchSortBy,
        Field(
            description=(
                "'relevance' (default), 'submitted' (original submission date) or "
                "'updated' (latest version's date)."
            ),
        ),
    ] = "relevance",
    sort_order: Annotated[
        arxiv.SearchSortOrder,
        Field(description="'descending' (default) or 'ascending'."),
    ] = "descending",
) -> dict[str, Any]:
    """Search arXiv preprints with field prefixes and boolean operators (slim triage list).

    Returns ``{total_results, result_count, results}``. Hits warm the cache so
    follow-up ``get_paper_metadata(arxiv_id)`` calls are free. arXiv serves only
    the first 10,000 hits per query — narrow the query rather than paging past.
    """
    start, _ = page_bounds(page, max_results)
    result = await arxiv.search_papers(
        query, max_results=max_results, start=start, sort_by=sort_by, sort_order=sort_order
    )
    if "error" in result:
        return enrich_error(result, _arxiv_search_suggestion(result))

    results = [
        {
            "arxiv_id": arxiv.id_from_entry(p),
            "title": p.get("title"),
            "first_author": _first_author_name(p),
            "author_count": len(dict_list(p.get("authors"))),
            "published_year": _published_year(p),
        }
        for p in dict_list(result.get("entries"))
    ]
    return _search_envelope(result, results)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_crossref_by_title(
    title: Annotated[
        str,
        Field(description="Paper title or bibliographic query string."),
    ],
    year: Annotated[
        int | None,
        _year_field("Publication year to filter results. Optional but recommended."),
    ] = None,
    max_results: Annotated[int, _max_results_field(crossref.MAX_SEARCH_ROWS)] = 5,
) -> dict[str, Any]:
    """Search Crossref by title/bibliographic string to discover a DOI (also covers bioRxiv).

    Returns ``{total_results, result_count, results}`` and warms the Crossref
    cache (making follow-up ``get_paper_references(doi, source="crossref")`` free).
    """
    response = await crossref.search_works(title, year=year, rows=max_results)
    if "error" in response:
        return enrich_error(
            response, "Try a more specific title or use search_arxiv if it's a preprint."
        )

    results = []
    for item in response.get("items", []):
        authors = dict_list(item.get("author"))
        results.append(
            {
                "doi": item.get("DOI"),
                "title": unwrap_first(item.get("title")),
                "first_author": _crossref_first_author(authors),
                "author_count": len(authors),
                "year": crossref.work_date(item)[0],
            }
        )

    return _search_envelope(response, results)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_openreview(
    query: Annotated[
        str,
        Field(
            description="Paper title, author name, or free-text query for OpenReview "
            "forum submissions (e.g. ICLR, COLM, TMLR, NeurIPS). Plain text, not a "
            "field syntax; use `field='title'` to narrow to title matches.",
            min_length=1,
        ),
    ],
    field: Annotated[
        openreview.SearchField,
        Field(
            description="Which submission field to search: 'all' (default), 'title', "
            "'authors', or 'abstract'."
        ),
    ] = "all",
    api_version: Annotated[
        openreview.ApiVersion,
        Field(
            description="OpenReview API generation: 'v2' (default, 2024+ venues such as "
            "ICLR 2024–2026, COLM, TMLR; 20 req/min) or 'v1' (pre-2024 venues such as "
            "ICLR 2017–2023; 5 req/min)."
        ),
    ] = "v2",
    max_results: Annotated[int, _max_results_field(openreview.MAX_SEARCH_LIMIT)] = 10,
    page: PAGE = 1,
    include_dblp: Annotated[
        bool,
        Field(
            description="Include mirrored DBLP.org records. Default False — DBLP mirrors "
            "often outrank the native conference submission; filtering them client-side "
            "may leave `result_count` below `max_results`."
        ),
    ] = False,
    include_bibtex: Annotated[
        bool,
        Field(
            description="Include each submission's verbatim `_bibtex` string in the "
            "result rows. Default False to keep search triage compact."
        ),
    ] = False,
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Search OpenReview forum submissions for venue confirmation, IDs, and BibTeX (anonymous).

    Returns ``{total_results, result_count, api_version, results}`` where each hit
    carries ``openreview_id``, ``title``, ``first_author``, ``author_count``,
    ``venue``, ``venueid``, ``year``, ``url``, ``has_pdf``, and ``is_dblp`` (plus
    ``bibtex`` when ``include_bibtex=True``). Reviews and comments are excluded
    upstream. Try ``api_version='v1'`` for pre-2024 venues (e.g. ICLR 2017–2023).
    """
    start, _ = page_bounds(page, max_results)
    response = await openreview.search_notes(
        query,
        field=field,
        api_version=api_version,
        limit=max_results,
        offset=start,
        force_refresh=force_refresh,
    )
    if "error" in response:
        return enrich_error(
            response,
            "Retry if OpenReview is temporarily unavailable or rate-limited, narrow "
            "with field='title', or switch api_version ('v1' for pre-2024 venues).",
        )

    results: list[dict[str, Any]] = []
    for note in dict_list(response.get("notes")):
        is_dblp = bool(note.get("is_dblp"))
        if is_dblp and not include_dblp:
            continue
        authors = str_list(note.get("authors"))
        row: dict[str, Any] = {
            "openreview_id": note.get("openreview_id"),
            "title": note.get("title"),
            "first_author": authors[0] if authors else None,
            "author_count": len(authors),
            "venue": note.get("venue"),
            "venueid": note.get("venueid"),
            "year": note.get("year"),
            "url": note.get("url"),
            "has_pdf": bool(note.get("has_pdf")),
            "is_dblp": is_dblp,
        }
        if include_bibtex:
            row["bibtex"] = note.get("bibtex")
        results.append(row)

    return {**_search_envelope(response, results), "api_version": api_version}


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_pmlr(
    query: Annotated[
        str,
        Field(
            description="Title or author keywords to match inside a PMLR volume "
            "(case- and diacritic-insensitive). Pass an empty string only to inspect "
            "a volume's first entries.",
        ),
    ],
    volume: Annotated[
        str | None,
        Field(
            description="PMLR volume number (e.g. 'v235' or '235' for ICML 2024, "
            "'v267' for ICML 2025). Omit to resolve by venue + year from the cached catalog."
        ),
    ] = None,
    venue: Annotated[
        str | None,
        Field(
            description="Venue name or acronym when `volume` is omitted (e.g. 'ICML', "
            "'AISTATS', 'COLT', 'CoRL', 'CHIL', 'UAI')."
        ),
    ] = None,
    year: Annotated[
        int | None,
        _year_field("Conference year when resolving a volume by `venue` + `year`."),
    ] = None,
    max_results: Annotated[int, _max_results_field(pmlr.MAX_SEARCH_RESULTS)] = 10,
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Search papers in a PMLR proceedings volume (ICML, AISTATS, COLT, CoRL, CHIL; zero auth).

    Returns ``{volume, total_results, result_count, results}`` where each hit
    carries ``pmlr_id`` (chain as ``pmlr:<pmlr_id>`` into ``get_paper_metadata``,
    ``get_paper_bibtex``, or ``download_pdf``), ``title``, ``first_author``,
    ``author_count``, ``url``, and ``pdf_url``. Volume indexes cache for 30 days
    (1 HTTP request per volume).
    """
    if volume is None and venue is None and year is None:
        return {
            "error": "Provide `volume` (e.g. 'v235') or `venue` + `year` (e.g. venue='ICML', year=2024).",
            "retryable": False,
            "suggestion": "Specify volume='v235' or venue='ICML' with year=2024 to select a PMLR volume.",
        }

    response = await pmlr.search_papers(
        query,
        volume=volume,
        venue=venue,
        year=year,
        limit=max_results,
        force_refresh=force_refresh,
    )
    if "error" in response:
        return enrich_error(
            response,
            "Pass `volume` explicitly (e.g. 'v235') or check the matching_volumes list.",
        )

    results = []
    for item in dict_list(response.get("papers")):
        authors = str_list(item.get("authors"))
        results.append(
            {
                "pmlr_id": item.get("pmlr_id"),
                "title": item.get("title"),
                "first_author": authors[0] if authors else None,
                "author_count": len(authors),
                "url": item.get("url"),
                "pdf_url": item.get("pdf_url"),
            }
        )
    return {"volume": response.get("volume"), **_search_envelope(response, results)}


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_neurips(
    query: Annotated[
        str,
        Field(
            description="Title or author keywords to match inside a NeurIPS year index "
            "(case- and diacritic-insensitive).",
        ),
    ],
    year: Annotated[
        int,
        Field(
            description="NeurIPS conference year (1987–present).",
            ge=neurips.MIN_YEAR,
            le=SEARCH_YEAR_MAX,
        ),
    ],
    max_results: Annotated[int, _max_results_field(neurips.MAX_SEARCH_RESULTS)] = 10,
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Search papers in a NeurIPS proceedings year index (``proceedings.neurips.cc``, zero auth).

    Returns ``{year, total_results, result_count, results}`` where each hit
    carries ``neurips_id`` (chain as ``neurips:<neurips_id>`` into
    ``get_paper_metadata``, ``get_paper_bibtex``, or ``download_pdf``), ``title``,
    ``first_author``, ``author_count``, and ``url``. Annual indexes cache for
    30 days (1 HTTP request per year).
    """
    response = await neurips.search_papers(
        query,
        year=year,
        limit=max_results,
        force_refresh=force_refresh,
    )
    if "error" in response:
        return enrich_error(
            response,
            "Verify the NeurIPS conference year (1987–present) or retry if proceedings.neurips.cc is temporarily unavailable.",
        )

    results = []
    for item in dict_list(response.get("papers")):
        authors = str_list(item.get("authors"))
        results.append(
            {
                "neurips_id": item.get("neurips_id"),
                "title": item.get("title"),
                "first_author": authors[0] if authors else None,
                "author_count": len(authors),
                "url": item.get("url"),
            }
        )
    return {"year": response.get("year"), **_search_envelope(response, results)}


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_openalex(
    query: Annotated[
        str,
        Field(
            description="Free-text query, matched against title, abstract and "
            "fulltext. Plain words, not a field syntax — for field-scoped "
            "queries use search_arxiv. May be omitted when filtering by author_id."
        ),
    ] = "",
    year: Annotated[
        int | None,
        _year_field("Exact publication year to filter results. Optional."),
    ] = None,
    from_year: Annotated[
        int | None,
        _year_field("Inclusive lower publication year bound. Ignored if year is set."),
    ] = None,
    to_year: Annotated[
        int | None,
        _year_field("Inclusive upper publication year bound. Ignored if year is set."),
    ] = None,
    author_id: Annotated[
        str | None,
        Field(
            description="Filter to works by an author — OpenAlex author ID (A5023888391) "
            "or ORCID (bare, orcid:-prefixed, or URL). Combine with empty query and "
            "sort='cited_by_count' or 'publication_date' to list an author's papers."
        ),
    ] = None,
    is_oa: Annotated[
        bool | None,
        Field(description="Filter by open-access status: true for OA only, false for closed."),
    ] = None,
    sort: Annotated[
        openalex.SearchSort,
        Field(
            description=(
                "'relevance' (default), 'cited_by_count' (most-cited first), or "
                "'publication_date' (newest first)."
            ),
        ),
    ] = "relevance",
    page: PAGE = 1,
    max_results: Annotated[int, _max_results_field(openalex.MAX_SEARCH_RESULTS)] = 10,
) -> dict[str, Any]:
    """Search or filter OpenAlex works (slim triage list; warms the works cache).

    Supports free-text ``query``, ``year`` or ``from_year``/``to_year``,
    ``author_id`` (OpenAlex ID or ORCID — omit ``query`` to list an author's
    papers at 1/10th the credit cost), ``is_oa``, ``sort``, and ``page``.
    """
    if not query.strip() and not author_id:
        return {
            "error": "Provide a non-empty query or an author_id filter.",
            "retryable": False,
            "suggestion": (
                "Pass a topic query, or pass author_id (from search_authors or "
                "get_paper_authors) to list an author's works."
            ),
        }
    if year is None and from_year is not None and to_year is not None and from_year > to_year:
        return {
            "error": f"Invalid year range: from_year ({from_year}) > to_year ({to_year}).",
            "retryable": False,
            "suggestion": "Swap from_year and to_year so from_year <= to_year.",
        }

    response = await openalex.search_works(
        query,
        year=year,
        from_year=from_year,
        to_year=to_year,
        author_id=author_id,
        is_oa=is_oa,
        sort=sort,
        page=page,
        rows=max_results,
    )
    if "error" in response:
        return enrich_error(
            response,
            "Retry if OpenAlex is temporarily unavailable, or broaden the query — "
            "it matches words, not a field syntax.",
        )

    results = [format_openalex_work_triage(work) for work in response.get("items", [])]
    return _search_envelope(response, results)


def _last_known_institution(author: dict[str, Any]) -> str | None:
    """The first of an OpenAlex author's last-known institutions, or None."""
    return next(
        iter(institution_names(author.get("last_known_institutions"), "display_name")), None
    )


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_authors(
    query: Annotated[
        str,
        Field(
            description="Author name to search for, e.g. 'Yoshua Bengio'. "
            "Plain text, not a field syntax.",
            min_length=1,
        ),
    ],
    max_results: Annotated[int, _max_results_field(openalex.MAX_SEARCH_RESULTS)] = 10,
) -> dict[str, Any]:
    """Find an author by name on OpenAlex (slim triage list; warms ``get_author`` cache).

    One name often matches multiple records — disambiguate via ``works_count``,
    ``cited_by_count``, ``last_known_institution``, and ``orcid``, then chain
    ``get_author(openalex_id)``.
    """
    response = await openalex.search_authors(query, rows=max_results)
    if "error" in response:
        return enrich_error(
            response,
            "Retry if OpenAlex is temporarily unavailable, or try a different "
            "spelling — this matches names, not affiliations or topics.",
        )

    results = [
        {
            "openalex_id": author.get("id"),
            "name": author.get("display_name"),
            "orcid": author.get("orcid"),
            "last_known_institution": _last_known_institution(author),
            "works_count": author.get("works_count"),
            "cited_by_count": author.get("cited_by_count"),
            "h_index": as_dict(author.get("summary_stats")).get("h_index"),
        }
        for author in response.get("items", [])
    ]

    return _search_envelope(response, results)


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def autocomplete_openalex(
    query: Annotated[
        str,
        Field(
            description="A name or title prefix, e.g. 'university of mich' or "
            "'attention is all'. Matched as typeahead, not full text.",
            min_length=1,
        ),
    ],
    entity_type: Annotated[
        openalex.AutocompleteEntity,
        Field(description="Which OpenAlex entity collection to match the name against."),
    ] = "works",
) -> dict[str, Any]:
    """Fast typeahead from a name/title prefix to an OpenAlex ID (0 credits; uncached, max 10 hits).

    Use instead of ``search_openalex`` when you know what a work/author/institution
    is called; chain into ``get_paper_metadata``, ``get_author``, or ``get_institution``.
    """
    response = await openalex.autocomplete(query, entity_type=entity_type)
    if "error" in response:
        return enrich_error(
            response,
            "Retry if OpenAlex is temporarily unavailable, or shorten the query — "
            "this matches a name from its start, not words anywhere in a record.",
        )

    results = [
        {
            "openalex_id": item.get("id"),
            "name": item.get("display_name"),
            "hint": item.get("hint"),
            "entity_type": item.get("entity_type"),
            "external_id": item.get("external_id"),
            "works_count": item.get("works_count"),
            "cited_by_count": item.get("cited_by_count"),
        }
        for item in response.get("items", [])
    ]

    return _search_envelope(response, results)


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def find_in_paper(
    identifier: PAPER_ID,
    query: Annotated[
        str,
        Field(
            description=(
                "Text to find. Always matched literally — regex characters are "
                "escaped, so you cannot pass a pattern."
            ),
            min_length=1,
        ),
    ],
    max_results: Annotated[
        int,
        Field(description="Max matches to return in document order.", ge=1, le=100),
    ] = 20,
    case_sensitive: Annotated[
        bool,
        Field(
            description=(
                "Match case-sensitively. Default False — academic prose "
                "capitalisation is unreliable."
            ),
        ),
    ] = False,
    whole_words: Annotated[
        bool,
        Field(
            description=(
                "Wrap the query in word boundaries so 'set' won't match "
                "'subset'. Default False (substring match)."
            ),
        ),
    ] = False,
    normalize: Annotated[
        bool,
        Field(
            description=(
                "Fold diacritics (NFKD + strip combining marks) before "
                "matching, so 'cafe' matches 'café' and vice versa. Offsets, "
                "match and snippet stay aligned to the original text. Word "
                "boundaries remain ASCII-oriented, so whole_words stays "
                "unreliable for non-Latin scripts."
            ),
        ),
    ] = False,
) -> dict[str, Any]:
    """Find every literal occurrence of ``query`` inside one converted paper (local, no network).

    Returns ``{query, paper_identifier, result_count, truncated, results}``.
    Chain hits into ``get_paper_section(identifier, str(section_index), offset=char_offset)``.
    Use ``search_cached_papers`` to find *which* paper mentions a topic.
    """
    read = await read_markdown(
        identifier,
        lambda markdown: papers.find_in_markdown(
            markdown,
            query,
            max_results=max_results,
            case_sensitive=case_sensitive,
            whole_words=whole_words,
            normalize=normalize,
        ),
    )
    if isinstance(read, dict):
        return read
    target, (hits, truncated) = read
    return {
        "query": query,
        "paper_identifier": target["canonical"],
        "result_count": len(hits),
        "truncated": truncated,
        "results": hits,
    }


_UNINDEXABLE_REASONS: dict[str, str] = {
    corpus.NO_INDEXABLE_TOKENS: (
        "contain no letters or digits in any script (punctuation- or "
        "symbol-only), so there is nothing to index"
    ),
    corpus.UNREADABLE: ("could not be read from the cache — re-import them with import_paper"),
}

_UNINDEXABLE_SAMPLE = 10


def _unindexable_note(reasons: set[str]) -> str:
    """Explain why the reported papers are absent from the keyword index."""
    described = [_UNINDEXABLE_REASONS[r] for r in sorted(reasons) if r in _UNINDEXABLE_REASONS]
    if not described:
        described = ["could not be indexed"]
    return (
        "These cached papers are not in the keyword index: they "
        + "; ".join(described)
        + ". They will never match this search. Use find_in_paper on them "
        "directly if you need to check their contents."
    )


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def search_cached_papers(
    query: Annotated[
        str,
        Field(
            description=(
                "Free-text query against the converted-markdown cache. "
                "Tokenised on words, stopwords dropped, and matched as a "
                "bag-of-words — 'variational dropout' ranks by how often each "
                "term appears, not strictly the bigram."
            ),
        ),
    ],
    top_k: Annotated[
        int,
        Field(description="Max BM25 hits to return.", ge=1, le=corpus.MAX_TOP_K),
    ] = 10,
    namespace: CACHE_SEARCH_NAMESPACE = None,
    normalize: Annotated[
        bool,
        Field(
            description=(
                "Fold diacritics on both the query and the documents before "
                "tokenising, so 'cafe' and 'café' rank identically. Snippet "
                "offsets stay aligned to the original markdown."
            ),
        ),
    ] = False,
    force_refresh: Annotated[
        bool,
        Field(
            description=(
                "Rebuild every index entry instead of trusting the per-file "
                "mtime/size staleness check. The index updates incrementally "
                "on its own; use this only if a cached file changed without "
                "its modification time changing."
            ),
        ),
    ] = False,
) -> dict[str, Any]:
    """BM25 keyword search across all locally converted papers (SQLite FTS5).

    Answers "which cached paper mentioned X?". Chain hits via
    ``get_paper_section(canonical_id, str(section_index))`` or ``find_in_paper``.
    Pure keyword match (no synonyms); reports any unindexable files separately.
    """

    def _search_and_diagnose() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        hits = corpus.search(
            query,
            top_k=top_k,
            namespace=namespace,
            normalize=normalize,
            force_refresh=force_refresh,
        )
        return hits, corpus.unindexable(namespace, refresh=False)

    try:
        results, skipped = await asyncio.to_thread(_search_and_diagnose)
    except (sqlite3.Error, OSError) as exc:
        return {
            "error": f"The local search index could not be read: {exc}",
            "retryable": True,
            "suggestion": (
                "Retry the search. If it keeps failing, call it once with "
                "force_refresh=True to rebuild the index, or use find_in_paper "
                "to search a specific paper directly."
            ),
        }
    response: dict[str, Any] = {
        "query": query,
        "result_count": len(results),
        "results": results,
    }

    if skipped:
        response["unindexable_count"] = len(skipped)
        response["unindexable"] = skipped[:_UNINDEXABLE_SAMPLE]
        response["unindexable_note"] = _unindexable_note({r["reason"] for r in skipped})
    return response
