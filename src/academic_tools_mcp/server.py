"""Thin MCP server entry point; importing ``tools/*`` registers all ``@mcp.tool`` handlers."""

from typing import Any

from .app import READ_ONLY_LOCAL_ANNOTATIONS, mcp
from .net import stats
from .tools import (  # noqa: F401 — side-effect import registers @mcp.tool handlers
    graph,
    paper,
    paperswithcode,
    pipeline,
    search,
    wikipedia,
)
from .util import config

# Tool groups operators can disable at startup via DISABLED_TOOL_GROUPS.
TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "paper": (
        "get_paper_metadata",
        "get_papers_metadata",
        "get_paper_authors",
        "get_paper_abstract",
        "get_paper_bibtex",
        "get_paper_versions",
        "get_paper_reviews",
        "get_author",
        "get_institution",
        "get_paper_updates",
    ),
    "pipeline": (
        "download_pdf",
        "convert_paper",
        "get_paper_sections",
        "get_paper_section",
        "get_paper_markdown",
        "get_paper_links",
        "get_paper_page_text",
        "render_paper_page",
        "import_paper",
        "list_cached_papers",
    ),
    "graph": (
        "get_paper_references_count",
        "get_paper_references",
        "get_paper_citations_count",
        "get_paper_citations",
    ),
    "search": (
        "search_arxiv",
        "search_crossref_by_title",
        "search_openreview",
        "search_pmlr",
        "search_neurips",
        "search_openalex",
        "search_authors",
        "autocomplete_openalex",
        "find_in_paper",
        "search_cached_papers",
    ),
    "wikipedia": ("search_wikipedia", "get_wikipedia_summary"),
    "paperswithcode": (
        "get_paper_code",
        "get_paper_catalog",
        "get_paper_evaluations",
        "get_pwc_task",
        "get_benchmark_leaderboard",
        "search_paperswithcode",
    ),
}


def resolve_disabled_tools(raw_groups: str | None) -> set[str]:
    """Resolve a comma-separated ``DISABLED_TOOL_GROUPS`` string to tool names."""
    if not raw_groups:
        return set()
    disabled: set[str] = set()
    for part in raw_groups.split(","):
        group = part.strip().lower()
        if group in TOOL_GROUPS:
            disabled.update(TOOL_GROUPS[group])
    return disabled


_DISABLED_TOOLS = resolve_disabled_tools(config.get("DISABLED_TOOL_GROUPS"))
if _DISABLED_TOOLS:
    mcp.disable(names=_DISABLED_TOOLS, components={"tool"})


# Gated on ENABLE_DEBUG_TOOLS at import so agents never see internal counters by default.
_DEBUG_TOOLS_ENABLED = config.flag("ENABLE_DEBUG_TOOLS")

if _DEBUG_TOOLS_ENABLED:

    @mcp.tool(annotations=READ_ONLY_LOCAL_ANNOTATIONS)
    async def get_server_stats() -> dict[str, Any]:
        """Operator-only: snapshot cumulative cache, HTTP, and in-flight counters per namespace.

        Returns ``{providers, env_file}`` where absent counters are zero and
        ``env_file`` is the loaded ``.env`` path (or null).
        """
        return stats.snapshot()


if __name__ == "__main__":
    mcp.run()
