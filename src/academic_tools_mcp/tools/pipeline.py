"""PDF pipeline tools: download / convert / sections / section / import."""

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastmcp import Context
from fastmcp.utilities.types import Image
from pydantic import Field

from .. import corpus, imports, openaccess, papers, routing
from ..app import (
    CACHE_SEARCH_NAMESPACE,
    CACHE_WRITE_LOCAL_ANNOTATIONS,
    CACHE_WRITE_NETWORK_ANNOTATIONS,
    PAGE,
    PAGE_SIZE,
    PAPER_ID,
    PIPELINE_CHAIN,
    READ_ONLY_LOCAL_ANNOTATIONS,
    enrich_error,
    mcp,
    not_converted_error,
    page_bounds,
    read_markdown,
    resolve_paper_target,
)
from ..download import artifact
from ..papers import pdf_inspect
from ..providers import acl, arxiv, biorxiv, neurips, openalex, openreview, pmc, pmlr
from ..util import doinorm

SECTION_HARNESS_CAP = 200000

SECTION_OFFSET = Annotated[
    int,
    Field(description="Start character offset (pass next_offset to page).", ge=0),
]
SECTION_MAX_CHARS = Annotated[
    int,
    Field(description="Max characters to return (~4 chars/token).", ge=1, le=SECTION_HARNESS_CAP),
]


def _pdf_not_cached_error(identifier: str) -> dict[str, Any]:
    """Uniform error for "no usable PDF is cached"; no ``retryable``, since nothing was tried."""
    return {
        "error": f"PDF not cached for: {identifier}.",
        "suggestion": (
            f"Run the pipeline first: {PIPELINE_CHAIN}. For PDFs outside "
            "arXiv/bioRxiv/ACL, fetch the file yourself and hand it to "
            "import_paper (accepts .pdf or .md/.markdown)."
        ),
    }


_INTERNAL_PATH_KEYS = ("path", "markdown_path")

# Conversion modes whose markdown a new PDF did not produce, so a download keeps it.
_NOT_FROM_PDF = frozenset({"imported", "html", "jats"})

_PROGRESS_HEARTBEAT_SECONDS = 15.0


async def _safe_report_progress(
    ctx: Context, progress: float, total: float | None = None, message: str | None = None
) -> None:
    """Emit a progress notification without letting a transport error abort the tool."""
    with contextlib.suppress(Exception):
        await ctx.report_progress(progress=progress, total=total, message=message)


@asynccontextmanager
async def _progress_heartbeat(ctx: Context | None, label: str) -> AsyncGenerator[None]:
    """Send periodic MCP progress heartbeats while a long-running operation executes."""
    if ctx is None:
        yield
        return

    started = time.monotonic()
    await _safe_report_progress(ctx, 0.0, None, f"Starting {label}...")

    async def _beat() -> None:
        while True:
            await asyncio.sleep(_PROGRESS_HEARTBEAT_SECONDS)
            elapsed = time.monotonic() - started
            await _safe_report_progress(
                ctx, round(elapsed, 1), None, f"{label} in progress ({elapsed:.0f}s elapsed)..."
            )

    task = asyncio.create_task(_beat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await _safe_report_progress(ctx, 1.0, 1.0, f"Finished {label}.")


def _markup_source(
    namespace: str,
    identifier: str,
    *,
    force_refresh: bool,
    has_usable_pdf: bool = False,
) -> tuple[Callable[[], Awaitable[dict[str, Any]]], papers.MarkupMode, str] | None:
    """Return ``(fetch_markup, mode, label)`` to try before PDF conversion, or ``None``.

    Tries arXiv HTML, bioRxiv JATS, or (for unclaimed DOIs/work IDs with no cached
    PDF) Europe PMC JATS. Providers are looked up at call time so test patches apply.
    """
    if namespace == arxiv.NAMESPACE:
        return (
            lambda: arxiv.get_html(identifier, force_refresh=force_refresh),
            "html",
            "arXiv's HTML rendering",
        )
    if namespace == biorxiv.NAMESPACE:
        return (
            lambda: biorxiv.get_jats(identifier, force_refresh=force_refresh),
            "jats",
            f"{biorxiv.LABEL}'s JATS full text",
        )
    if (
        namespace == routing.NAMESPACE
        and not has_usable_pdf
        and (doinorm.looks_like_doi(identifier) or openalex.is_work_id(identifier))
    ):
        return (
            lambda: pmc.get_jats(identifier, force_refresh=force_refresh),
            "jats",
            f"{pmc.LABEL}'s JATS full text",
        )
    return None


_MARKDOWN_EXTS = {".md", ".markdown"}


def _strip_internal_paths(result: dict[str, Any]) -> dict[str, Any]:
    """Drop cache paths: agents drive this pipeline by identifier, not by file."""
    return {k: v for k, v in result.items() if k not in _INTERNAL_PATH_KEYS}


async def _download_pdf_by_provider(
    identifier: str, *, force_refresh: bool = False, allow_oa_url: bool = False
) -> dict[str, Any]:
    """Resolve *identifier*, download its PDF via the matching provider, and invalidate stale markdown.

    Fresh downloads drop derived markdown/sections unless the markdown is non-PDF
    (``imported``, ``html``, ``jats``) and ``force_refresh`` is false.
    """
    resolved = await resolve_paper_target(identifier, force_refresh=force_refresh)
    if isinstance(resolved, dict):
        return resolved
    identifier, target = resolved
    ns = target["namespace"]

    if ns == arxiv.NAMESPACE:
        result = await arxiv.download_pdf(identifier, force_refresh=force_refresh)
    elif ns == acl.NAMESPACE:
        result = await acl.download_pdf(identifier, force_refresh=force_refresh)
    elif ns == biorxiv.NAMESPACE:
        result = await biorxiv.download_pdf(identifier, force_refresh=force_refresh)
    elif ns == openreview.NAMESPACE:
        result = await openreview.download_pdf(identifier, force_refresh=force_refresh)
    elif ns == pmlr.NAMESPACE:
        result = await pmlr.download_pdf(identifier, force_refresh=force_refresh)
    elif ns == neurips.NAMESPACE:
        result = await neurips.download_pdf(identifier, force_refresh=force_refresh)
    elif allow_oa_url:
        result = await openaccess.download_pdf(identifier, force_refresh=force_refresh)
    else:
        return {
            "error": (
                f"Cannot auto-download PDF for identifier: {identifier!r}. "
                "Direct download is only supported for arXiv IDs, "
                "bioRxiv/medRxiv DOIs (10.1101/...), ACL Anthology papers, "
                "and OpenReview IDs (openreview:<id>)."
            ),
            "suggestion": (
                "For a generic publisher DOI or OpenAlex work ID, retry with "
                "allow_oa_url=True to fetch the open-access PDF URL OpenAlex reports "
                f"(if any). {imports.IMPORT_SUGGESTION}"
            ),
        }

    if "error" in result:
        return enrich_error(
            result,
            "Wait and retry — the provider is temporarily unavailable."
            if result.get("retryable") is True
            else imports.IMPORT_SUGGESTION,
        )

    if result.get("cached") is False:
        canonical = target["canonical"]
        async with papers.sections_lock(ns, canonical):
            if force_refresh or papers.recorded_conversion_mode(ns, canonical) not in _NOT_FROM_PDF:
                papers.drop_derived(ns, canonical)
                result["cascaded_invalidated"] = ["markdown", "sections"]

    return result


@mcp.tool(annotations=CACHE_WRITE_NETWORK_ANNOTATIONS)
async def download_pdf(
    identifier: PAPER_ID,
    force_refresh: Annotated[
        bool,
        Field(
            description="Re-download the PDF even if cached (invalidates derived markdown/sections)."
        ),
    ] = False,
    allow_oa_url: Annotated[
        bool,
        Field(
            description="For non-native DOIs/PMIDs/work IDs, allow fetching the OA PDF URL OpenAlex reports."
        ),
    ] = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Download and cache a paper's PDF (step 1 of the PDF pipeline).

    Auto-downloads arXiv, bioRxiv/medRxiv, ACL Anthology, and OpenReview; other
    DOIs require ``allow_oa_url=True`` (fetches only OpenAlex's OA URL) or
    ``import_paper``. A fresh download drops derived markdown/sections (except
    imported/HTML/JATS unless ``force_refresh=True``).
    """
    async with _progress_heartbeat(ctx, f"PDF download for {identifier}"):
        return _strip_internal_paths(
            await _download_pdf_by_provider(
                identifier, force_refresh=force_refresh, allow_oa_url=allow_oa_url
            )
        )


def _convert_suggestion(result: dict[str, Any], mode: str) -> str:
    """Return cause-specific recovery advice for a PDF conversion failure."""
    if result.get("busy"):
        return (
            "Another PDF is converting. Wait and retry, read sections of papers "
            "already converted, or retry this one with mode='fast' — a degraded "
            "text-only extraction that skips the lock."
        )
    if result.get("timed_out"):
        if mode == "full":
            return (
                "Full conversion exceeded its timeout. Retry with mode='fast' for "
                "a degraded plain-text fallback, or raise PDF_CONVERT_TIMEOUT to "
                "keep the full-quality markdown."
            )
        return (
            "Fast extraction exceeded its timeout, so a fast retry hits the same "
            "wall. Retry with mode='full', whose budget is far longer, or raise "
            "PDF_FAST_CONVERT_TIMEOUT."
        )
    return (
        "Read the error above — it names what failed. A missing or misconfigured "
        f"converter is an operator fix, not a retry. {imports.IMPORT_SUGGESTION}"
    )


def _total_approx_tokens(sections: list[dict[str, Any]]) -> int:
    """Sum ``approx_tokens`` across a section index."""
    return sum(int(s.get("approx_tokens", 0)) for s in sections)


def _finish_convert(result: dict[str, Any]) -> dict[str, Any]:
    """Strip internal paths and attach ``total_approx_tokens`` to a conversion result."""
    cleaned = _strip_internal_paths(result)
    cleaned["total_approx_tokens"] = _total_approx_tokens(cleaned.get("sections", []))
    return cleaned


@mcp.tool(annotations=CACHE_WRITE_NETWORK_ANNOTATIONS)
async def convert_paper(
    identifier: PAPER_ID,
    force_refresh: Annotated[
        bool, Field(description="Drop cached markdown/sections and re-run conversion.")
    ] = False,
    mode: Annotated[
        Literal["full", "fast"],
        Field(
            description="'full' (default, slow, serialized, keeps tables/equations) or 'fast' (plain text, no lock)."
        ),
    ] = "full",
    prefer_pdf: Annotated[
        bool,
        Field(
            description="Skip arXiv HTML / bioRxiv JATS / Europe PMC JATS and convert "
            "the cached PDF directly. Useful when an HTML rendering is an empty shell "
            "or drops tables/appendices."
        ),
    ] = False,
    ctx: Context | None = None,
) -> dict[str, Any]:
    """Convert a paper to markdown and index its sections (step 2 of the PDF pipeline).

    Tries arXiv HTML, bioRxiv JATS, or (when no PDF is cached) Europe PMC JATS
    first (seconds, no PDF needed), else converts the cached PDF. Returns
    ``{sections, total_approx_tokens, sections_detected, cached, conversion_mode}``
    — proceed straight to ``get_paper_section`` or ``get_paper_markdown``. Full
    mode is serialized server-wide (concurrent calls return ``busy: True``);
    ``mode="fast"`` is degraded plain text without the lock.
    """
    # Do not thread force_refresh into ID resolution: it means "re-convert", not "re-resolve ID".
    resolved = await resolve_paper_target(identifier)
    if isinstance(resolved, dict):
        return resolved
    identifier, target = resolved
    pdf = target["pdf_path"]
    has_pdf = artifact.is_usable_pdf(pdf)

    markup_error: dict[str, Any] | None = None
    markup_label = ""
    source = (
        None
        if prefer_pdf
        else _markup_source(
            target["namespace"],
            identifier,
            force_refresh=force_refresh,
            has_usable_pdf=has_pdf,
        )
    )
    if source is not None:
        fetch_markup, markup_mode, markup_label = source
        converted = await papers.convert_markup(
            target["namespace"],
            target["canonical"],
            fetch_markup,
            mode=markup_mode,
            force_refresh=force_refresh,
        )
        if converted is not None and "error" not in converted:
            return _finish_convert(converted)
        markup_error = converted

    if not has_pdf:
        if markup_error is not None:
            return _strip_internal_paths(
                enrich_error(
                    markup_error,
                    f"{markup_label} is temporarily unavailable. Retry, or run "
                    "download_pdf and then convert_paper to convert the PDF instead.",
                )
            )
        return _pdf_not_cached_error(identifier)

    # When caller explicitly asks for PDF, don't serve an earlier HTML/JATS cache hit.
    effective_refresh = force_refresh or (
        prefer_pdf
        and papers.recorded_conversion_mode(target["namespace"], target["canonical"])
        in ("html", "jats")
    )
    async with _progress_heartbeat(ctx, f"PDF conversion ({mode}) for {identifier}"):
        result = await papers.convert_pdf(
            pdf,
            target["namespace"],
            target["canonical"],
            force_refresh=effective_refresh,
            mode=mode,
        )
    if "error" in result:
        return _strip_internal_paths(enrich_error(result, _convert_suggestion(result, mode)))
    return _finish_convert(result)


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def get_paper_sections(
    identifier: PAPER_ID,
    force_refresh: Annotated[
        bool, Field(description="Re-parse cached markdown into sections (local, no network).")
    ] = False,
) -> dict[str, Any]:
    """Inspect the section index of an already-converted or imported paper (local, no network).

    Returns ``{total_sections, total_approx_tokens, sections_detected,
    conversion_mode, sections}``. Optional right after ``convert_paper``, which
    already returns ``sections`` and ``total_approx_tokens``.
    """
    # Do not thread force_refresh: this tool is strictly local (no network ID refresh).
    resolved = await resolve_paper_target(identifier)
    if isinstance(resolved, dict):
        return resolved
    identifier, target = resolved
    sections_data = await papers.get_or_parse_sections(
        target["namespace"], target["canonical"], force_refresh=force_refresh
    )
    if sections_data is None:
        return not_converted_error(identifier)

    sections_list = sections_data["sections"]
    detected = sections_data["sections_detected"]
    response: dict[str, Any] = {
        "total_sections": len(sections_list),
        "total_approx_tokens": _total_approx_tokens(sections_list),
        "sections_detected": detected,
        "conversion_mode": sections_data.get("conversion_mode"),
        "sections": sections_list,
    }
    if not detected:
        response["sections_note"] = (
            "No headings were found in the converted markdown, so the whole "
            "document is a single synthetic 'Preamble' section — this is not a "
            "one-section paper. Section titles are unavailable; use "
            "find_in_paper to locate content, or re-run convert_paper with "
            "mode='full' if this was converted with mode='fast' (the fast "
            "backend emits plain text with no headings)."
        )
    return response


@mcp.tool(
    annotations=READ_ONLY_LOCAL_ANNOTATIONS,
    meta={"anthropic/maxResultSizeChars": SECTION_HARNESS_CAP},
)
async def get_paper_section(
    identifier: PAPER_ID,
    section: Annotated[
        str,
        Field(
            description="Integer index (e.g. '0') or case-insensitive title "
            "substring (e.g. 'Introduction'). Diacritics are ignored when "
            "nothing matches exactly, so 'Resume' finds 'Résumé'. "
            "Call get_paper_sections to see the available sections."
        ),
    ],
    offset: SECTION_OFFSET = 0,
    max_chars: SECTION_MAX_CHARS = 16000,
) -> dict[str, Any]:
    """Read a slice of a section's body (final step of the PDF pipeline).

    Returns ``{index, title, content, offset, chars_returned, total_chars,
    approx_tokens, has_more, next_offset}``.
    """
    try:
        section_key: int | str = int(section)
    except ValueError:
        section_key = section

    read = await read_markdown(
        identifier,
        lambda markdown: papers.get_section_content(
            markdown, section_key, offset=offset, max_chars=max_chars
        ),
    )
    return read if isinstance(read, dict) else read[1]


@mcp.tool(
    annotations=READ_ONLY_LOCAL_ANNOTATIONS,
    meta={"anthropic/maxResultSizeChars": SECTION_HARNESS_CAP},
)
async def get_paper_markdown(
    identifier: PAPER_ID,
    offset: SECTION_OFFSET = 0,
    max_chars: SECTION_MAX_CHARS = 100000,
) -> dict[str, Any]:
    """Read a slice of a converted paper's full markdown document.

    Alternative to ``get_paper_section`` for reading the whole paper in one call;
    for long papers or targeted lookup, prefer ``find_in_paper`` and
    ``get_paper_section``. Returns ``{content, offset, chars_returned,
    total_chars, approx_tokens, has_more, next_offset}``.
    """
    read = await read_markdown(
        identifier,
        lambda markdown: papers.get_markdown_content(markdown, offset=offset, max_chars=max_chars),
    )
    return read if isinstance(read, dict) else read[1]


@mcp.tool(annotations=CACHE_WRITE_LOCAL_ANNOTATIONS)
async def import_paper(
    file_path: Annotated[
        str,
        Field(
            description="Path to a local .pdf or .md/.markdown file. "
            "Absolute or ~/-prefixed paths recommended. "
            "PDF is routed through the conversion pipeline; markdown is "
            "imported directly and skips conversion."
        ),
    ],
    identifier: PAPER_ID,
    force_refresh: Annotated[
        bool,
        Field(
            description="Overwrite any cached copy for this identifier (drops derived markdown for PDFs)."
        ),
    ] = False,
) -> dict[str, Any]:
    """Import a local ``.pdf`` or ``.md``/``.markdown`` file into the paper cache.

    Routes into the provider namespace matching ``identifier`` (or ``manual``
    for freeform labels). Markdown imports skip ``convert_paper`` and are
    indexed immediately.
    """
    ext = Path(file_path).suffix.lower()
    if ext != ".pdf" and ext not in _MARKDOWN_EXTS:
        return {
            "error": f"Unsupported file extension {ext!r}.",
            "suggestion": (
                "Pass a .pdf (routed through the conversion pipeline) or a "
                ".md/.markdown file (imported directly, skipping conversion). "
                "Convert or rename the file first if it is neither."
            ),
        }

    resolved = await resolve_paper_target(identifier, force_refresh=force_refresh)
    if isinstance(resolved, dict):
        return resolved
    identifier, target = resolved

    importer = imports.import_local_pdf if ext == ".pdf" else imports.import_markdown
    async with papers.sections_lock(target["namespace"], target["canonical"]):
        result = _strip_internal_paths(
            await asyncio.to_thread(importer, file_path, identifier, force_refresh=force_refresh)
        )
    if ext != ".pdf" and "sections" in result:
        result["section_count"] = len(result.pop("sections"))
    return result


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def list_cached_papers(
    namespace: CACHE_SEARCH_NAMESPACE = None,
    converted_only: Annotated[
        bool,
        Field(description="Only list papers that already have converted markdown."),
    ] = False,
    page: PAGE = 1,
    page_size: PAGE_SIZE = 50,
) -> dict[str, Any]:
    """Inventory downloaded PDFs and converted markdown in the local cache (local, no network).

    Returns ``{total_papers, converted_count, pdf_only_count, total_disk_bytes,
    page, page_size, has_more, papers}``. Chain ``canonical_id`` into
    ``get_paper_sections``, ``get_paper_section``, ``get_paper_markdown``,
    ``find_in_paper``, or ``convert_paper``.
    """
    inventory = await asyncio.to_thread(
        corpus.list_cached, namespace, converted_only=converted_only
    )
    all_papers = inventory["papers"]
    start, end = page_bounds(page, page_size)
    return {
        **inventory,
        "page": page,
        "page_size": page_size,
        "has_more": end < len(all_papers),
        "papers": all_papers[start:end],
    }


async def _resolve_cached_pdf(identifier: str) -> tuple[routing.Target, Path] | dict[str, Any]:
    """Resolve *identifier* to its cached PDF path, or return a structured error dict."""
    resolved = await resolve_paper_target(identifier)
    if isinstance(resolved, dict):
        return resolved
    _ident, target = resolved
    pdf_path = target["pdf_path"]
    if not artifact.is_usable_pdf(pdf_path):
        return _pdf_not_cached_error(identifier)
    return target, pdf_path


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def get_paper_links(
    identifier: PAPER_ID,
    include_citations: Annotated[
        bool,
        Field(
            description="Include DOI resolver (doi.org) and arXiv abstract/PDF links. "
            "Default False filters citation noise so code/dataset/project links stand out."
        ),
    ] = False,
    include_page1_text_urls: Annotated[
        bool,
        Field(
            description="Also scan page-1 plain text for URLs printed without PDF /URI "
            "annotations (e.g. title-page footnotes). Default True."
        ),
    ] = True,
) -> dict[str, Any]:
    """Extract deduplicated HTTP(S) link annotations and page-1 URLs from a cached PDF (local).

    Returns ``{paper_identifier, page_count, link_count, filtered_citation_count,
    links}`` where each entry carries ``url``, ``page``, ``source``
    (``'annotation'`` or ``'page1_text'``), and ``anchor``. Useful when markdown
    conversion drops hyperlinks or title-page URLs. Requires ``download_pdf`` or
    ``import_paper`` first (and the optional ``[fast]`` ``pymupdf`` extra).
    """
    resolved = await _resolve_cached_pdf(identifier)
    if isinstance(resolved, dict):
        return resolved
    target, pdf_path = resolved

    result = await asyncio.to_thread(
        pdf_inspect.extract_pdf_links,
        pdf_path,
        include_citations=include_citations,
        include_page1_text_urls=include_page1_text_urls,
    )
    if "error" in result:
        return enrich_error(result, "Re-download or re-import the PDF if it is corrupt.")
    return {"paper_identifier": target["canonical"], **result}


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def get_paper_page_text(
    identifier: PAPER_ID,
    start_page: Annotated[
        int,
        Field(description="1-based first PDF page to extract (default 1 — title page).", ge=1),
    ] = 1,
    end_page: Annotated[
        int | None,
        Field(
            description="1-based last PDF page (inclusive). Defaults to start_page "
            "(single page); max span 10 pages per call.",
            ge=1,
        ),
    ] = None,
    max_chars: Annotated[
        int,
        Field(description="Max characters to return.", ge=1, le=SECTION_HARNESS_CAP),
    ] = 32000,
) -> dict[str, Any]:
    """Extract layout-preserved raw text for a PDF page slice (local, no network).

    Returns ``{paper_identifier, page_count, start_page, end_page, char_count,
    truncated, text}``. Preserves title-page affiliations, footnotes, and raw
    appendix text that HTML/markdown conversions can drop. Requires a cached PDF.
    """
    resolved = await _resolve_cached_pdf(identifier)
    if isinstance(resolved, dict):
        return resolved
    target, pdf_path = resolved

    result = await asyncio.to_thread(
        pdf_inspect.extract_pdf_pages_text,
        pdf_path,
        start_page=start_page,
        end_page=end_page,
        max_chars=max_chars,
    )
    if "error" in result:
        return enrich_error(result, "Check start_page/end_page bounds against the PDF page count.")
    return {"paper_identifier": target["canonical"], **result}


@mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
async def render_paper_page(
    identifier: PAPER_ID,
    page: Annotated[
        int,
        Field(description="1-based PDF page number to render as a PNG image.", ge=1),
    ] = 1,
    dpi: Annotated[
        int,
        Field(
            description="Render resolution in DPI (72–300, default 150).",
            ge=pdf_inspect.MIN_RENDER_DPI,
            le=pdf_inspect.MAX_RENDER_DPI,
        ),
    ] = pdf_inspect.DEFAULT_RENDER_DPI,
) -> Image | dict[str, Any]:
    """Render one page of a cached PDF to a PNG image for visual inspection (local, no network).

    Returns a PNG image (or an ``{error, ...}`` dict if the PDF is not cached or
    ``page`` is out of bounds). Use to verify table bolding/underlines, figures,
    and bar-chart data labels that text layers cannot represent.
    """
    resolved = await _resolve_cached_pdf(identifier)
    if isinstance(resolved, dict):
        return resolved
    _target, pdf_path = resolved

    rendered = await asyncio.to_thread(pdf_inspect.render_pdf_page, pdf_path, page=page, dpi=dpi)
    if isinstance(rendered, dict):
        return enrich_error(rendered, "Check the page number against the PDF page count.")
    png_bytes, _page_count, _width, _height = rendered
    return Image(data=png_bytes, format="png")


@mcp.resource("papers://cached", mime_type="application/json")
async def cached_papers_resource() -> str:
    """MCP resource exposing the local downloaded/converted paper inventory as JSON."""
    inventory = await asyncio.to_thread(corpus.list_cached)
    return json.dumps(inventory, indent=2)
