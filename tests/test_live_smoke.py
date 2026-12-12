"""Opt-in live-upstream smoke tests verifying real API schemas and parsers.

Skipped by default (``addopts = "-m 'not live'"`` in ``pyproject.toml``).
Run explicitly to check for upstream API drift:

    uv run pytest -m live -v
"""

import pytest

from academic_tools_mcp.net import clients
from academic_tools_mcp.providers import (
    acl,
    arxiv,
    biorxiv,
    crossref,
    openalex,
    opencitations,
    paperswithcode,
    pmc,
    wikipedia,
)

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
async def _close_live_clients():
    """Close pooled httpx clients opened during a live smoke test."""
    yield
    await clients.aclose_all()


@pytest.mark.asyncio
async def test_live_arxiv() -> None:
    paper = await arxiv.get_paper("1706.03762")
    assert "error" not in paper, paper
    assert "attention" in (paper.get("title") or "").lower()
    assert paper.get("authors")


@pytest.mark.asyncio
async def test_live_openalex() -> None:
    work = await openalex.get_work("10.1038/nature14539")
    assert "error" not in work, work
    assert "deep learning" in (work.get("title") or "").lower()
    assert isinstance(work.get("cited_by_count"), int)


@pytest.mark.asyncio
async def test_live_crossref() -> None:
    work = await crossref.get_work("10.1038/nature14539")
    assert "error" not in work, work
    assert work.get("DOI", "").lower() == "10.1038/nature14539"
    assert work.get("title")


@pytest.mark.asyncio
async def test_live_biorxiv() -> None:
    paper = await biorxiv.get_paper("10.1101/2020.01.22.914952")
    assert "error" not in paper, paper
    assert paper.get("title")
    assert paper.get("versions")


@pytest.mark.asyncio
async def test_live_acl_anthology() -> None:
    paper = await acl.get_paper("N19-1423")
    assert "error" not in paper, paper
    assert paper.get("anthology_id") == "N19-1423"
    assert "bert" in (paper.get("title") or "").lower()


@pytest.mark.asyncio
async def test_live_opencitations() -> None:
    res = await opencitations.get_reference_count("10.1038/nature14539")
    assert "error" not in res, res
    assert isinstance(res.get("count"), int)
    assert res["count"] > 0


@pytest.mark.asyncio
async def test_live_wikipedia() -> None:
    summary = await wikipedia.get_summary("Transformer (deep learning architecture)")
    assert "error" not in summary, summary
    assert summary.get("title")
    assert summary.get("extract")


@pytest.mark.asyncio
async def test_live_paperswithcode() -> None:
    paper = await paperswithcode.get_paper("1706.03762")
    assert "error" not in paper, paper
    assert "attention" in (paper.get("title") or "").lower()


@pytest.mark.asyncio
async def test_live_europe_pmc_jats() -> None:
    jats = await pmc.get_jats("10.1038/s41586-021-03819-2")
    assert "error" not in jats, jats
    assert "<article" in jats.get("markup", "")
