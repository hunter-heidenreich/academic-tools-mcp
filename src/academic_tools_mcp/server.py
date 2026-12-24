"""Thin MCP server entry point; importing ``tools/*`` registers all ``@mcp.tool`` handlers."""

import os
from typing import Any

# PyMuPDF defaults message/log output to stdout, which would corrupt MCP JSON-RPC.
os.environ.setdefault("PYMUPDF_MESSAGE", "fd:2")
os.environ.setdefault("PYMUPDF_LOG", "fd:2")

from .app import READ_ONLY_LOCAL_ANNOTATIONS, mcp
from .net import stats
from .tools import (
    graph,
    paper,
    paperswithcode,
    pipeline,
    search,
    wikipedia,
)
from .util import config

_TOOL_MODULES = {
    "paper": paper,
    "pipeline": pipeline,
    "graph": graph,
    "search": search,
    "wikipedia": wikipedia,
    "paperswithcode": paperswithcode,
}

# Tool groups operators can disable at startup via DISABLED_TOOL_GROUPS.
TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    group: tuple(
        meta.name or name
        for name, obj in vars(mod).items()
        if (meta := getattr(obj, "__fastmcp__", None)) is not None
        and getattr(meta, "type", None) == "tool"
    )
    for group, mod in _TOOL_MODULES.items()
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
