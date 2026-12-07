"""The automatic OpenAlex fallback when arXiv fails transiently.

Regression: arXiv's export edge can reject requests with HTTP 403/406 or transient
5xx/network errors while OpenAlex still indexes the paper under its DataCite DOI
(``10.48550/arXiv.<bare_id>``).
"""

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import arxiv, openalex
from academic_tools_mcp.tools import paper

_ARXIV_ID = "2301.00001"
_DATACITE_DOI = f"10.48550/arXiv.{_ARXIV_ID}"

_EDGE_403_ERROR = {
    "error": (
        "arXiv refused the request (HTTP 403). "
        "Either the identifier or query is one arXiv will not resolve, or the edge is "
        "refusing this client for now. Transient — wait and retry."
    ),
    "retryable": True,
}

_EDGE_406_ERROR = {
    "error": (
        "arXiv refused the request (HTTP 406). "
        "Either the identifier or query is one arXiv will not resolve, or the edge is "
        "refusing this client for now. Transient — wait and retry."
    ),
    "retryable": True,
}

_TRANSIENT_503_ERROR = {"error": "arXiv server error (HTTP 503).", "retryable": True}

_WORK = {
    "id": "https://openalex.org/W4316000001",
    "doi": f"https://doi.org/{_DATACITE_DOI}",
    "title": "Attention Is All You Need (Preprint)",
    "publication_year": 2023,
    "publication_date": "2023-01-01",
    "type": "preprint",
    "authorships": [
        {
            "author": {"id": "https://openalex.org/A1", "display_name": "Ada Lovelace"},
            "author_position": "first",
            "institutions": [{"display_name": "Analytical Engine Lab"}],
        }
    ],
    "abstract_inverted_index": {"Transformers": [0], "scale": [1], "well.": [2]},
}


def _serve(monkeypatch, arxiv_result, openalex_result):
    """Stub arXiv (singleton + batch) and OpenAlex; return OpenAlex (doi, force_refresh) calls."""
    asked: list[tuple[str, bool]] = []

    async def fake_arxiv(arxiv_id, *, force_refresh=False):
        return dict(arxiv_result)

    async def fake_arxiv_batch(arxiv_ids, *, force_refresh=False):
        return {arxiv.canonical_arxiv_id(i): dict(arxiv_result) for i in arxiv_ids}

    async def fake_openalex(doi, *, force_refresh=False):
        asked.append((doi, force_refresh))
        return dict(openalex_result)

    monkeypatch.setattr(arxiv, "get_paper", fake_arxiv)
    monkeypatch.setattr(arxiv, "get_papers_batch", fake_arxiv_batch)
    monkeypatch.setattr(openalex, "get_work", fake_openalex)
    return asked


class TestFallsBackOnUpstreamTransient:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(_EDGE_403_ERROR, id="edge_403"),
            pytest.param(_EDGE_406_ERROR, id="edge_406"),
            pytest.param(_TRANSIENT_503_ERROR, id="http_503"),
        ],
    )
    async def test_metadata(self, monkeypatch, error):
        asked = _serve(monkeypatch, error, _WORK)

        result = await server.get_paper_metadata(_ARXIV_ID)

        assert asked == [(_DATACITE_DOI, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == _ARXIV_ID
        assert result["title"] == _WORK["title"]
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_authors(self, monkeypatch):
        _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_paper_authors(_ARXIV_ID)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == _ARXIV_ID
        assert result["authors"][0]["name"] == "Ada Lovelace"
        assert result["page_institutions"] == ["Analytical Engine Lab"]
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_abstract(self, monkeypatch):
        _serve(monkeypatch, _EDGE_406_ERROR, _WORK)

        result = await server.get_paper_abstract(_ARXIV_ID)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == _ARXIV_ID
        assert result["abstract"] == "Transformers scale well."
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_bibtex(self, monkeypatch):
        _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_paper_bibtex(_ARXIV_ID)

        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == _ARXIV_ID
        assert "Attention Is All You Need" in result["bibtex"]
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_batch(self, monkeypatch):
        asked = _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_papers_metadata([_ARXIV_ID])

        assert asked == [(_DATACITE_DOI, False)]
        entry = result["papers"][0]
        assert entry["_input"] == _ARXIV_ID
        assert entry["_source"] == "openalex"
        assert entry["_canonical_id"] == _ARXIV_ID
        assert entry["title"] == _WORK["title"]
        assert entry["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_follow_published_does_not_chain_from_a_fallback(self, monkeypatch):
        asked = _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_paper_metadata(_ARXIV_ID, follow_published=True)

        assert asked == [(_DATACITE_DOI, False)], "only the fallback lookup; no journal chain"
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == _ARXIV_ID
        assert result["arxiv_unavailable"] is True
        assert "followed_published" not in result

    @pytest.mark.asyncio
    async def test_a_served_arxiv_record_carries_no_flag(self, monkeypatch):
        asked = _serve(
            monkeypatch,
            {
                "id": f"http://arxiv.org/abs/{_ARXIV_ID}v1",
                "title": "Served by arXiv",
                "summary": "Abstract",
                "authors": [],
                "links": [],
            },
            _WORK,
        )

        result = await server.get_paper_metadata(_ARXIV_ID)

        assert asked == []
        assert result["_source"] == "arxiv"
        assert "arxiv_unavailable" not in result


class TestDataCiteDoiConstruction:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("identifier", "expected_canonical", "expected_doi"),
        [
            pytest.param("2301.00001", "2301.00001", "10.48550/arXiv.2301.00001", id="new_bare"),
            pytest.param(
                "2301.00001v2", "2301.00001v2", "10.48550/arXiv.2301.00001", id="new_versioned"
            ),
            pytest.param(
                "hep-th/9901001",
                "hep-th/9901001",
                "10.48550/arXiv.hep-th/9901001",
                id="old_bare",
            ),
            pytest.param(
                "hep-th/9901001v1",
                "hep-th/9901001v1",
                "10.48550/arXiv.hep-th/9901001",
                id="old_versioned",
            ),
        ],
    )
    async def test_strips_version_suffix_for_openalex_lookup(
        self, monkeypatch, identifier, expected_canonical, expected_doi
    ):
        asked = _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_paper_metadata(identifier)

        assert asked == [(expected_doi, False)]
        assert result["_source"] == "openalex"
        assert result["_canonical_id"] == expected_canonical
        assert result["arxiv_unavailable"] is True


class TestForceRefreshPropagation:
    @pytest.mark.asyncio
    async def test_singleton_propagates_force_refresh(self, monkeypatch):
        asked = _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_paper_metadata(_ARXIV_ID, force_refresh=True)

        assert asked == [(_DATACITE_DOI, True)]
        assert result["arxiv_unavailable"] is True

    @pytest.mark.asyncio
    async def test_batch_propagates_force_refresh(self, monkeypatch):
        asked = _serve(monkeypatch, _EDGE_403_ERROR, _WORK)

        result = await server.get_papers_metadata([_ARXIV_ID], force_refresh=True)

        assert asked == [(_DATACITE_DOI, True)]
        assert result["papers"][0]["arxiv_unavailable"] is True


class TestDoesNotFallBack:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                {"error": f"No paper found for arXiv ID: {_ARXIV_ID}", "not_found": True},
                id="not_found",
            ),
            pytest.param(
                {"error": "Local backpressure", "retryable": True, "backpressure": True},
                id="backpressure",
            ),
            pytest.param(
                {"error": "quota spent", "retryable": True, "quota_exhausted": True},
                id="quota",
            ),
            pytest.param({"error": "arXiv HTTP 400: bad request"}, id="unflagged"),
        ],
    )
    async def test_non_upstream_transient_errors_stay_arxiv_errors(self, monkeypatch, error):
        asked = _serve(monkeypatch, error, _WORK)

        result = await server.get_paper_metadata(_ARXIV_ID)

        assert asked == []
        assert result["error"] == error["error"]
        assert "suggestion" in result
        assert "openalex_fallback_retryable" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                {"error": f"No paper found for arXiv ID: {_ARXIV_ID}", "not_found": True},
                id="not_found",
            ),
            pytest.param(
                {"error": "Local backpressure", "retryable": True, "backpressure": True},
                id="backpressure",
            ),
            pytest.param(
                {"error": "quota spent", "retryable": True, "quota_exhausted": True},
                id="quota",
            ),
        ],
    )
    async def test_batch_non_upstream_transient_errors_do_not_fall_back(self, monkeypatch, error):
        asked = _serve(monkeypatch, error, _WORK)

        result = await server.get_papers_metadata([_ARXIV_ID])

        assert asked == []
        entry = result["papers"][0]
        assert entry["error"] == error["error"]
        assert "suggestion" in entry
        assert "openalex_fallback_retryable" not in entry


class TestOpenAlexAlsoFails:
    @pytest.mark.asyncio
    async def test_a_transient_openalex_failure_is_flagged(self, monkeypatch):
        _serve(monkeypatch, _EDGE_403_ERROR, {"error": "OpenAlex HTTP 503", "retryable": True})

        result = await server.get_paper_bibtex(_ARXIV_ID)

        assert result["error"] == _EDGE_403_ERROR["error"]
        assert result["retryable"] is True
        assert result["openalex_fallback_retryable"] is True

    @pytest.mark.asyncio
    async def test_a_definitive_openalex_miss_returns_the_arxiv_error_unflagged(self, monkeypatch):
        _serve(monkeypatch, _EDGE_406_ERROR, {"error": "No work found", "not_found": True})

        result = await server.get_paper_abstract(_ARXIV_ID)

        assert result["error"] == _EDGE_406_ERROR["error"]
        assert "openalex_fallback_retryable" not in result

    @pytest.mark.asyncio
    async def test_batch_transient_openalex_failure_is_flagged(self, monkeypatch):
        _serve(monkeypatch, _EDGE_403_ERROR, {"error": "OpenAlex HTTP 503", "retryable": True})

        result = await server.get_papers_metadata([_ARXIV_ID])

        entry = result["papers"][0]
        assert entry["_input"] == _ARXIV_ID
        assert entry["error"] == _EDGE_403_ERROR["error"]
        assert entry["retryable"] is True
        assert entry["openalex_fallback_retryable"] is True

    @pytest.mark.asyncio
    async def test_batch_definitive_openalex_miss_returns_the_arxiv_error_unflagged(
        self, monkeypatch
    ):
        _serve(monkeypatch, _EDGE_403_ERROR, {"error": "No work found", "not_found": True})

        result = await server.get_papers_metadata([_ARXIV_ID])

        entry = result["papers"][0]
        assert entry["_input"] == _ARXIV_ID
        assert entry["error"] == _EDGE_403_ERROR["error"]
        assert "openalex_fallback_retryable" not in entry

    @pytest.mark.asyncio
    async def test_fetch_source_keeps_the_arxiv_source_on_a_double_failure(self, monkeypatch):
        _serve(monkeypatch, _EDGE_403_ERROR, {"error": "No work found", "not_found": True})

        source, canonical, obj = await paper._fetch_source(_ARXIV_ID)

        assert source == "arxiv"
        assert canonical == _ARXIV_ID
        assert "suggestion" not in obj  # still un-enriched
