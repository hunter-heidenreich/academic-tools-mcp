"""Tests for get_paper_*'s opt-in Crossref fallback on OpenAlex 404.

When OpenAlex returns a *definitive* 404 for a DOI (tagged ``not_found:
True``), ``fallback_crossref=True`` falls back to Crossref, whose indexing of
new/niche DOIs is often ahead of OpenAlex. The fallback must fire ONLY on a
true 404 — never on a transient OpenAlex error — and is off by default.
"""

import pytest

from academic_tools_mcp.providers import arxiv, biorxiv, crossref, openalex
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import make_crossref_work, stub_async, stub_async_fail

_ALL_TOOLS = ("get_paper_metadata", "get_paper_authors", "get_paper_abstract", "get_paper_bibtex")
_CROSSREF_WORK = make_crossref_work()
_CROSSREF_FULL = {
    "DOI": "10.1162/tacl_a_99999",
    "title": ["A Brand New Paper Not Yet In OpenAlex"],
    "container-title": ["Transactions of the ACL"],
    "type": "journal-article",
    "issued": {"date-parts": [[2026, 5]]},
    "volume": "14",
    "issue": "3",
    "page": "270-273",
    "publisher": "MIT Press",
    "abstract": "<jats:title>Abstract</jats:title><jats:p>We show &amp; prove it.</jats:p>",
    "author": [
        {"given": "Ada", "family": "Lovelace", "sequence": "first"},
        {
            "given": "Ludwig",
            "family": "van Beethoven",
            "sequence": "additional",
            "affiliation": [{"name": "Bonn"}],
        },
        {"name": "The Consortium", "sequence": "additional"},
    ],
}


def _openalex_404(doi):
    return {"error": f"No work found for DOI: {doi}", "not_found": True}


def _stub_404_then_crossref(monkeypatch, work=None):
    """OpenAlex answers a definitive 404; Crossref answers with *work*."""
    stub_async(monkeypatch, openalex, "get_work", lambda doi, **kw: _openalex_404(doi))
    return stub_async(
        monkeypatch, crossref, "get_work", work if work is not None else _CROSSREF_FULL
    )


class TestCrossrefFallbackOn404:
    @pytest.mark.asyncio
    async def test_falls_back_to_crossref_on_404(self, monkeypatch):
        """OpenAlex 404 + fallback_crossref=True → Crossref-sourced record."""
        _stub_404_then_crossref(monkeypatch, work=_CROSSREF_WORK)

        result = await paper.get_paper_metadata("10.1162/tacl_a_99999", fallback_crossref=True)
        assert result["_source"] == "crossref"
        assert result["title"] == "A Brand New Paper Not Yet In OpenAlex"
        assert result["venue"] == "Transactions of the ACL"
        assert result["publication_year"] == 2026
        assert result["publication_date"] == "2026-05"
        assert result["type"] == "journal-article"
        assert result["is_oa"] is None
        assert result["oa_url"] is None
        assert result["pdf_url"] is None
        assert result["_canonical_id"] == "10.1162/tacl_a_99999"

    @pytest.mark.asyncio
    async def test_default_off_never_calls_crossref_on_all_four_tools(self, monkeypatch):
        """Default (fallback_crossref=False) stays opt-in across all four tools."""
        crossref_calls = _stub_404_then_crossref(monkeypatch)

        for tool_name in _ALL_TOOLS:
            result = await getattr(paper, tool_name)("10.1162/tacl_a_99999")
            assert "error" in result
            assert result.get("_source") != "crossref"
            assert "suggestion" in result
        assert crossref_calls == []

    @pytest.mark.asyncio
    async def test_transient_openalex_error_never_reaches_crossref(self, monkeypatch):
        """A transient OpenAlex error has no not_found marker, so none of the
        four tools fall back to Crossref even when fallback_crossref=True."""
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            {"error": "OpenAlex server error (HTTP 503). Transient — retry.", "retryable": True},
        )
        stub_async_fail(
            monkeypatch,
            crossref,
            "get_work",
            "a transient OpenAlex error must not trigger the fallback",
        )

        for tool_name in _ALL_TOOLS:
            result = await getattr(paper, tool_name)("10.1162/tacl_a_99999", fallback_crossref=True)
            assert "error" in result
            assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_crossref_also_misses_returns_openalex_error(self, monkeypatch):
        """OpenAlex 404 + Crossref also errors → fall through to the OpenAlex error."""
        stub_async(monkeypatch, openalex, "get_work", lambda doi, **kw: _openalex_404(doi))
        stub_async(
            monkeypatch,
            crossref,
            "get_work",
            lambda doi, **kw: {"error": f"No work found on Crossref for DOI: {doi}"},
        )

        result = await paper.get_paper_metadata("10.1162/tacl_a_99999", fallback_crossref=True)
        assert "error" in result
        assert result.get("_source") != "crossref"
        assert "No work found for DOI" in result["error"]


class TestFallbackHonoursForceRefresh:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("force_refresh", [True, False])
    async def test_force_refresh_is_threaded_to_crossref(self, monkeypatch, force_refresh):
        stub_async(monkeypatch, openalex, "get_work", {"error": "No work found", "not_found": True})
        calls = stub_async(
            monkeypatch,
            crossref,
            "get_work",
            lambda doi, **kw: {"DOI": doi, "title": ["T"], "type": "journal-article"},
        )

        await paper.get_paper_metadata(
            "10.1234/brand-new", force_refresh=force_refresh, fallback_crossref=True
        )

        assert calls[0][1].get("force_refresh") is force_refresh


class TestFallbackReachesAllFourTools:
    """Crossref fallback shapes for authors, abstract, and BibTeX."""

    @pytest.mark.asyncio
    async def test_authors_pages_match_the_openalex_shape(self, monkeypatch):
        _stub_404_then_crossref(monkeypatch)

        first = await paper.get_paper_authors(
            "10.1162/tacl_a_99999", fallback_crossref=True, page_size=2
        )
        assert first["_source"] == "crossref"
        assert first["_canonical_id"] == "10.1162/tacl_a_99999"
        assert first["author_count"] == 3
        assert first["has_more"] is True
        assert [a["name"] for a in first["authors"]] == ["Ada Lovelace", "Ludwig van Beethoven"]
        assert first["authors"][0]["position"] == "first"
        assert first["authors"][0]["openalex_id"] is None
        assert first["authors"][0]["is_corresponding"] is None
        assert first["page_institutions"] == ["Bonn"]
        assert first["page_institution_count"] == 1

        second = await paper.get_paper_authors(
            "10.1162/tacl_a_99999", fallback_crossref=True, page=2, page_size=2
        )
        assert [a["name"] for a in second["authors"]] == ["The Consortium"]
        assert second["has_more"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("work", "expected_abstract"),
        [
            pytest.param(_CROSSREF_FULL, "We show & prove it.", id="jats_rendered"),
            pytest.param(_CROSSREF_WORK, None, id="absent_is_null"),
        ],
    )
    async def test_abstract_rendering(self, monkeypatch, work, expected_abstract):
        _stub_404_then_crossref(monkeypatch, work=work)

        result = await paper.get_paper_abstract("10.1162/tacl_a_99999", fallback_crossref=True)

        assert result["_source"] == "crossref"
        assert result["title"] == "A Brand New Paper Not Yet In OpenAlex"
        assert result["abstract"] == expected_abstract

    @pytest.mark.asyncio
    async def test_bibtex_uses_crossrefs_own_type_vocabulary(self, monkeypatch):
        _stub_404_then_crossref(monkeypatch)

        result = await paper.get_paper_bibtex("10.1162/tacl_a_99999", fallback_crossref=True)
        entry = result["bibtex"]

        assert result["_source"] == "crossref"
        assert entry.startswith("@article{lovelace2026brand,")
        assert "author={Lovelace, Ada and van Beethoven, Ludwig and {The Consortium}}" in entry
        assert "journal={Transactions of the ACL}" in entry
        assert "volume={14}" in entry
        assert "number={3}" in entry
        assert "pages={270--273}" in entry
        assert "year={2026}" in entry
        assert "publisher={MIT Press}" in entry
        assert r"doi={10.1162/tacl\_a\_99999}" in entry


class TestFallbackFailureIsNotSwallowed:
    """Transient Crossref fallback failures are flagged; definitive misses are not."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("crossref_error", "expect_flag"),
        [
            pytest.param(
                {"error": "Crossref unavailable", "retryable": True}, True, id="transient"
            ),
            pytest.param({"error": "not in Crossref", "not_found": True}, False, id="definitive"),
        ],
    )
    async def test_crossref_fallback_error_signaling(
        self, monkeypatch, crossref_error, expect_flag
    ):
        stub_async(monkeypatch, openalex, "get_work", lambda doi, **kw: _openalex_404(doi))
        stub_async(monkeypatch, crossref, "get_work", crossref_error)

        for tool_name in _ALL_TOOLS:
            result = await getattr(paper, tool_name)("10.1162/tacl_a_99999", fallback_crossref=True)
            assert result["not_found"] is True
            if expect_flag:
                assert result["crossref_fallback_retryable"] is True
            else:
                assert "crossref_fallback_retryable" not in result


class TestFallbackIsOpenalexOnly:
    """`fallback_crossref` reaches OpenAlex-routed DOIs and never arXiv or bioRxiv."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "identifier"),
        [
            pytest.param(arxiv, "2301.99999", id="arxiv"),
            pytest.param(biorxiv, "10.1101/2026.01.01.999999", id="biorxiv"),
        ],
    )
    @pytest.mark.parametrize("tool", _ALL_TOOLS)
    async def test_preprint_misses_never_reach_crossref(
        self, monkeypatch, provider, identifier, tool
    ):
        stub_async(
            monkeypatch,
            provider,
            "get_paper",
            lambda ident, **kw: {"error": f"No paper found for {ident}", "not_found": True},
        )
        calls = stub_async(monkeypatch, crossref, "get_work", _CROSSREF_WORK)

        result = await getattr(paper, tool)(identifier, fallback_crossref=True)

        assert calls == []
        assert result.get("_source") != "crossref"
        assert result["not_found"] is True
        assert "crossref_fallback_retryable" not in result
