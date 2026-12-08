"""Minimal provider payload builders and async stubbing helpers."""

from __future__ import annotations

import inspect
from typing import Any

import pytest


def make_openalex_work(**overrides: Any) -> dict[str, Any]:
    """Build a minimal OpenAlex work dict with optional field overrides."""
    work: dict[str, Any] = {
        "id": "https://openalex.org/W1",
        "doi": "https://doi.org/10.1234/x",
        "title": "A Work",
        "publication_year": 2023,
        "type": "article",
    }
    work.update(overrides)
    return work


def make_crossref_work(**overrides: Any) -> dict[str, Any]:
    """Build a minimal Crossref work ``message`` dict with optional overrides."""
    work: dict[str, Any] = {
        "DOI": "10.1162/tacl_a_99999",
        "title": ["A Brand New Paper Not Yet In OpenAlex"],
        "container-title": ["Transactions of the ACL"],
        "type": "journal-article",
        "language": "en",
        "issued": {"date-parts": [[2026, 5]]},
    }
    work.update(overrides)
    return work


def make_arxiv_paper(**overrides: Any) -> dict[str, Any]:
    """Build a minimal parsed arXiv entry dict with optional overrides."""
    paper: dict[str, Any] = {
        "id": "http://arxiv.org/abs/2301.00001v1",
        "title": "A Paper",
        "summary": "Abstract.",
        "authors": [{"name": "Jane Doe"}],
        "published": "2023-01-01T00:00:00Z",
        "links": [],
    }
    paper.update(overrides)
    return paper


def make_biorxiv_paper(**overrides: Any) -> dict[str, Any]:
    """Build a minimal parsed bioRxiv record dict with optional overrides."""
    paper: dict[str, Any] = {
        "doi": "10.1101/2024.01.01.123",
        "title": "Preprint title",
        "authors": [{"name": "Jane Doe"}],
        "date": "2024-01-01",
        "server": "biorxiv",
    }
    paper.update(overrides)
    return paper


def make_acl_record(**overrides: Any) -> dict[str, Any]:
    """Build a minimal parsed ACL Anthology record dict with optional overrides."""
    record: dict[str, Any] = {
        "anthology_id": "W04-1013",
        "title": "ROUGE: A Package for Automatic Evaluation of Summaries",
        "authors": [
            {
                "name": "Chin-Yew Lin",
                "first": "Chin-Yew",
                "last": "Lin",
                "orcid": None,
                "affiliation": "ISI",
            }
        ],
        "abstract": "An abstract.",
        "booktitle": "Text Summarization Branches Out",
        "editors": [],
        "volume_type": "proceedings",
        "journal_volume": None,
        "journal_issue": None,
        "venues": ["ws"],
        "publisher": "Association for Computational Linguistics",
        "address": "Barcelona, Spain",
        "month": "July",
        "year": "2004",
        "pages": "74–81",
        "doi": None,
        "bibkey": "lin-2004-rouge",
        "url": "https://aclanthology.org/W04-1013/",
        "pdf_url": "https://aclanthology.org/W04-1013.pdf",
    }
    record.update(overrides)
    return record


def stub_async(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    attr: str,
    result: Any,
) -> list[tuple[tuple[Any, ...], dict[str, Any]]]:
    """Replace ``target.<attr>`` with an async stub returning *result* (or calling it).

    Shallow-copies dict results per call so in-place error enrichment cannot leak
    across calls. Returns the list of ``(args, kwargs)`` tuples seen by the stub.
    """
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def _fake(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        if callable(result):
            out = result(*args, **kwargs)
            return await out if inspect.isawaitable(out) else out
        if isinstance(result, dict):
            return dict(result)
        return result

    monkeypatch.setattr(target, attr, _fake)
    return calls


def stub_async_fail(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    attr: str,
    message: str = "unexpected call",
) -> None:
    """Replace ``target.<attr>`` with an async stub that fails the test if called."""

    async def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(message)

    monkeypatch.setattr(target, attr, _boom)
