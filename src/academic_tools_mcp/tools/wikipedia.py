"""Wikipedia tools: full-text article search and REST page summaries."""

from typing import Annotated, Any

from pydantic import Field

from ..app import (
    FORCE_REFRESH,
    READ_ONLY_NETWORK_ANNOTATIONS,
    enrich_error,
    mcp,
)
from ..providers import wikipedia


def _wikipedia_search_suggestion(result: dict[str, Any]) -> str:
    """Recovery advice for a failed Wikipedia search, one per cause."""
    # A refused request is `retryable: False`; a wait cannot help.
    if result.get("retryable") is False:
        return "Rewrite the query — Wikipedia rejected this one. Plain keywords work best."
    return "Wikipedia is temporarily unavailable; retry in a few seconds."


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def search_wikipedia(
    query: Annotated[
        str,
        Field(description="Search term or phrase to find Wikipedia articles for."),
    ],
    limit: Annotated[
        int,
        Field(
            description=f"Maximum results to return (1-{wikipedia.MAX_SEARCH_LIMIT}).",
            ge=1,
            le=wikipedia.MAX_SEARCH_LIMIT,
        ),
    ] = 5,
) -> dict[str, Any]:
    """Search the full text of Wikipedia articles (slim triage list).

    Returns ``{query, total_results, result_count, did_you_mean, results}``.
    Pass a hit's title to ``get_wikipedia_summary`` for the article extract, or
    retry with ``did_you_mean`` on zero hits.
    """
    response = await wikipedia.search(query, limit=limit)
    if "error" in response:
        return enrich_error(response, _wikipedia_search_suggestion(response))
    results = response.get("results", [])
    return {
        "query": query,
        "total_results": response.get("total_results") or 0,
        "result_count": len(results),
        "did_you_mean": response.get("did_you_mean"),
        "results": results,
    }


@mcp.tool(annotations=READ_ONLY_NETWORK_ANNOTATIONS)
async def get_wikipedia_summary(
    title: Annotated[
        str,
        Field(
            description="Wikipedia article title (e.g. 'Cytochrome P450'). "
            "Spaces and underscores both work."
        ),
    ],
    force_refresh: FORCE_REFRESH = False,
) -> dict[str, Any]:
    """Fetch the lead extract and metadata of an English Wikipedia article.

    Returns ``title``, ``canonical_title``, ``extract`` (empty on disambiguation
    pages), ``permalink`` (pinned to ``revision`` — cite this, not ``url``), and
    ``wikibase_item`` (Wikidata QID).
    """
    result = await wikipedia.get_summary(title, force_refresh=force_refresh)
    if "error" in result:
        return enrich_error(
            result,
            "Try search_wikipedia to find the correct title, or retry if "
            "Wikipedia is temporarily unavailable.",
        )
    return result
