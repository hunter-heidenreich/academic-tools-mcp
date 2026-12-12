"""Pure payload shapers for paper metadata, author pages, and entity profiles."""

from collections.abc import Callable
from typing import Any, Literal

from .. import routing
from ..app import openalex_arxiv_id, page_bounds, page_meta
from ..providers import arxiv, crossref, openalex
from ..util import doinorm
from ..util.jsonshape import as_dict, as_int, dict_list, non_empty_str, pick, str_list, unwrap_first

PaperSource = routing.MetadataSource | Literal["crossref"]


def format_openalex_work_triage(work: dict[str, Any]) -> dict[str, Any]:
    """Extract lean triage fields from one OpenAlex work (shared by search and citations)."""
    authorships = dict_list(work.get("authorships"))
    first_author = (
        as_dict(authorships[0].get("author")).get("display_name") if authorships else None
    )
    raw_doi = work.get("doi")
    return {
        "doi": doinorm.normalize(raw_doi) if isinstance(raw_doi, str) else None,
        "openalex_id": work.get("id"),
        "pmid": openalex.work_pmid(work),
        "pmcid": openalex.work_pmcid(work),
        "arxiv_id": openalex_arxiv_id(work),
        "title": work.get("title"),
        "first_author": first_author,
        "author_count": len(authorships),
        "publication_year": work.get("publication_year"),
        "cited_by_count": work.get("cited_by_count"),
        "is_oa": as_dict(work.get("open_access")).get("is_oa"),
    }


def arxiv_pdf_url(paper: dict[str, Any]) -> str | None:
    """Extract the PDF link from an arXiv entry's links list."""
    for link in dict_list(paper.get("links")):
        if link.get("title") == "pdf":
            return link.get("href")
    return None


def _pick(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return pick(data, keys, include_missing=True)


_ARXIV_KEYS = (
    "title",
    "published",
    "updated",
    "primary_category",
    "categories",
    "doi",
    "journal_ref",
    "comment",
)
_BIORXIV_KEYS = (
    "doi",
    "title",
    "date",
    "version",
    "type",
    "category",
    "license",
    "server",
    "published_doi",
    "published_journal",
    "published_date",
    "pdf_url",
)
_ACL_KEYS = (
    "anthology_id",
    "title",
    "doi",
    "year",
    "month",
    "booktitle",
    "volume_type",
    "journal_volume",
    "journal_issue",
    "venues",
    "publisher",
    "address",
    "pages",
    "bibkey",
    "url",
    "pdf_url",
)
_OPENREVIEW_KEYS = (
    "openreview_id",
    "forum",
    "title",
    "venue",
    "venueid",
    "year",
    "url",
    "has_pdf",
    "is_dblp",
)
_PMLR_KEYS = (
    "pmlr_id",
    "volume",
    "title",
    "venue",
    "year",
    "publication_date",
    "pages",
    "issn",
    "url",
    "pdf_url",
)
_NEURIPS_KEYS = (
    "neurips_id",
    "title",
    "venue",
    "volume",
    "year",
    "publication_date",
    "doi",
    "pages",
    "url",
    "pdf_url",
)


def format_arxiv_metadata(paper: dict[str, Any], canonical_id: str | None) -> dict[str, Any]:
    """Shape an arXiv entry into the ``get_paper_metadata`` response envelope."""
    return {
        "_source": "arxiv",
        "_canonical_id": canonical_id,
        "arxiv_id": arxiv.id_from_entry(paper),
        **_pick(paper, _ARXIV_KEYS),
        "pdf_url": arxiv_pdf_url(paper),
    }


def format_biorxiv_metadata(paper: dict[str, Any], canonical_id: str | None) -> dict[str, Any]:
    """Shape a bioRxiv/medRxiv record into the ``get_paper_metadata`` response envelope."""
    return {
        "_source": "biorxiv",
        "_canonical_id": canonical_id,
        **_pick(paper, _BIORXIV_KEYS),
        "funding": dict_list(paper.get("funding")),
    }


_SIMPLE_METADATA_KEYS: dict[PaperSource, tuple[str, ...]] = {
    "acl_anthology": _ACL_KEYS,
    "openreview": _OPENREVIEW_KEYS,
    "pmlr": _PMLR_KEYS,
    "neurips": _NEURIPS_KEYS,
}


_UNIFIED_METADATA_NULLS: dict[str, None] = {
    "pmid": None,
    "pmcid": None,
    "arxiv_id": None,
    "is_oa": None,
    "oa_status": None,
    "oa_url": None,
    "pdf_url": None,
}
_OPENALEX_WORK_KEYS = (
    "title",
    "doi",
    "publication_year",
    "publication_date",
    "type",
    "language",
    "cited_by_count",
)
_OPENALEX_OA_KEYS = ("is_oa", "oa_status", "oa_url")


def format_openalex_metadata(work: dict[str, Any], canonical_id: str | None) -> dict[str, Any]:
    """Shape an OpenAlex work into the ``get_paper_metadata`` response envelope."""
    primary_location = as_dict(work.get("primary_location"))
    source_obj = as_dict(primary_location.get("source"))
    oa = as_dict(work.get("open_access"))
    return {
        "_source": "openalex",
        "_canonical_id": canonical_id,
        **_pick(work, _OPENALEX_WORK_KEYS),
        "pmid": openalex.work_pmid(work),
        "pmcid": openalex.work_pmcid(work),
        "arxiv_id": openalex_arxiv_id(work),
        "venue": source_obj.get("display_name"),
        **_pick(oa, _OPENALEX_OA_KEYS),
        "pdf_url": openalex.best_pdf_url(work),
    }


def format_openalex_via_preprint(
    work: dict[str, Any],
    journal_canonical: str,
    *,
    source: str,
    preprint_key: str,
    preprint: Any,
) -> dict[str, Any]:
    """The journal work a ``follow_published`` chain reached, tagged with its preprint."""
    base = format_openalex_metadata(work, journal_canonical)
    base["_source"] = source
    base[preprint_key] = preprint
    base["followed_published"] = True
    return base


def format_crossref_metadata(work: dict[str, Any], canonical_id: str | None) -> dict[str, Any]:
    """Shape a Crossref work into the unified metadata envelope (OA/ID fields null)."""
    year, date = crossref.work_date(work)
    return {
        "_source": "crossref",
        "_canonical_id": canonical_id,
        **_UNIFIED_METADATA_NULLS,
        "title": unwrap_first(work.get("title")),
        "doi": work.get("DOI"),
        "publication_year": year,
        "publication_date": date,
        "type": work.get("type"),
        "language": work.get("language"),
        "venue": unwrap_first(work.get("container-title")),
        "cited_by_count": as_int(work.get("is-referenced-by-count")),
    }


_METADATA_FORMATTERS: dict[PaperSource, Callable[[dict[str, Any], str | None], dict[str, Any]]] = {
    "arxiv": format_arxiv_metadata,
    "biorxiv": format_biorxiv_metadata,
    "openalex": format_openalex_metadata,
    "crossref": format_crossref_metadata,
}


def format_metadata_by_source(
    source: PaperSource, obj: dict[str, Any], canonical_id: str | None
) -> dict[str, Any]:
    """Dispatch a raw provider object to its per-source formatter."""
    if keys := _SIMPLE_METADATA_KEYS.get(source):
        return {"_source": source, "_canonical_id": canonical_id, **_pick(obj, keys)}
    return _METADATA_FORMATTERS.get(source, format_openalex_metadata)(obj, canonical_id)


def search_envelope(response: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
    """Uniform ``{total_results, result_count, results}`` search triage envelope."""
    return {
        "total_results": response.get("total_results") or 0,
        "result_count": len(results),
        "results": results,
    }


def institution_names(items: Any, key: str) -> list[str]:
    """The non-empty string values of *key* across untyped institution rows."""
    return [name for inst in dict_list(items) if (name := non_empty_str(inst.get(key))) is not None]


def authors_page(
    rows: list[dict[str, Any]],
    start: int,
    end: int,
    *,
    build: Callable[[dict[str, Any]], tuple[dict[str, Any], list[str]]] | None = None,
) -> dict[str, Any]:
    """Slice ``rows[start:end]`` into a page of authors with a deduped institution roll-up."""
    page_authors: list[dict[str, Any]] = []
    page_institutions: list[str] = []
    for row in rows[start:end]:
        if build is None:
            page_authors.append(row)
            continue
        author, inst_names = build(row)
        for name in inst_names:
            if name not in page_institutions:
                page_institutions.append(name)
        page_authors.append(author)
    return {
        "author_count": len(rows),
        "authors": page_authors,
        "page_institution_count": len(page_institutions),
        "page_institutions": page_institutions,
    }


def format_openreview_authors(note: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """Format one page of OpenReview authors, pairing display names with ``authorids``."""
    names = str_list(note.get("authors"))
    authorids = str_list(note.get("authorids"))
    rows = [
        {"name": name, "openreview_id": authorids[i] if i < len(authorids) else None}
        for i, name in enumerate(names)
    ]
    return authors_page(rows, start, end)


def format_crossref_authors(work: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """Format one page of Crossref authors in :func:`format_openalex_authors`' shape."""

    def build(a: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        inst_names = institution_names(a.get("affiliation"), "name")
        return {
            "name": crossref.author_name(a),
            "openalex_id": None,
            "position": a.get("sequence"),
            "is_corresponding": None,
            "institutions": inst_names,
            "raw_affiliations": inst_names,
        }, inst_names

    return authors_page(dict_list(work.get("author")), start, end, build=build)


def format_openalex_authors(work: dict[str, Any], start: int, end: int) -> dict[str, Any]:
    """Format one page of OpenAlex authors and their deduped institutions."""

    def build(a: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        author_info = as_dict(a.get("author"))
        inst_names = institution_names(a.get("institutions"), "display_name")
        return {
            "name": author_info.get("display_name"),
            "openalex_id": author_info.get("id"),
            "position": a.get("author_position"),
            "is_corresponding": a.get("is_corresponding"),
            "institutions": inst_names,
            "raw_affiliations": str_list(a.get("raw_affiliation_strings")),
        }, inst_names

    return authors_page(dict_list(work.get("authorships")), start, end, build=build)


_AUTHOR_FORMATTERS: dict[PaperSource, Callable[[dict[str, Any], int, int], dict[str, Any]]] = {
    "crossref": format_crossref_authors,
    "openalex": format_openalex_authors,
    "openreview": format_openreview_authors,
}


def format_authors_by_source(
    source: PaperSource,
    obj: dict[str, Any],
    canonical_id: str | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    """Dispatch author paging and wrap in the shared paginated response envelope."""
    start, end = page_bounds(page, page_size)
    formatter = _AUTHOR_FORMATTERS.get(source)
    page_slice = (
        formatter(obj, start, end)
        if formatter is not None
        else authors_page(dict_list(obj.get("authors")), start, end)
    )
    result: dict[str, Any] = {
        "_source": source,
        "_canonical_id": canonical_id,
        **page_meta(page, page_size, page_slice["author_count"]),
        **page_slice,
    }
    if source == "biorxiv":
        result["author_corresponding"] = obj.get("author_corresponding")
        result["author_corresponding_institution"] = obj.get("author_corresponding_institution")
    return result


def _openalex_entity_base(entity: dict[str, Any]) -> dict[str, Any]:
    """Shared summary fields common to OpenAlex author and institution profiles."""
    stats = as_dict(entity.get("summary_stats"))
    return {
        "name": entity.get("display_name"),
        "openalex_id": entity.get("id"),
        "works_count": entity.get("works_count"),
        "cited_by_count": entity.get("cited_by_count"),
        "h_index": stats.get("h_index"),
        "i10_index": stats.get("i10_index"),
    }


def format_author_profile(author: dict[str, Any]) -> dict[str, Any]:
    """Shape an OpenAlex author object into ``get_author``'s response envelope."""
    current_institutions = institution_names(author.get("last_known_institutions"), "display_name")
    top_topics = [
        {"name": t.get("display_name"), "count": t.get("count")}
        for t in dict_list(author.get("topics"))[:5]
    ]
    affiliations = []
    for aff in dict_list(author.get("affiliations")):
        inst = as_dict(aff.get("institution"))
        raw_years = aff.get("years")
        years = raw_years if isinstance(raw_years, list) else []
        affiliations.append(
            {
                "institution": inst.get("display_name"),
                "country_code": inst.get("country_code"),
                "years": sorted(y for y in years if as_int(y) is not None),
            }
        )

    return {
        **_openalex_entity_base(author),
        "orcid": author.get("orcid"),
        "current_institutions": current_institutions,
        "top_topics": top_topics,
        "affiliations": affiliations,
    }


def format_institution_profile(institution: dict[str, Any]) -> dict[str, Any]:
    """Shape an OpenAlex institution object into ``get_institution``'s response envelope."""
    geo = as_dict(institution.get("geo"))
    alternative_names = str_list(institution.get("display_name_acronyms")) + str_list(
        institution.get("display_name_alternatives")
    )
    # Lineage includes the institution itself; the rest is what sits above it.
    self_id = institution.get("id")
    parent_institutions = [
        oa_id for oa_id in str_list(institution.get("lineage")) if oa_id != self_id
    ]

    return {
        **_openalex_entity_base(institution),
        "ror": institution.get("ror"),
        "country_code": institution.get("country_code"),
        "type": institution.get("type"),
        "homepage_url": institution.get("homepage_url"),
        "city": geo.get("city"),
        "region": geo.get("region"),
        "alternative_names": alternative_names[:10],
        "parent_institutions": parent_institutions,
    }
