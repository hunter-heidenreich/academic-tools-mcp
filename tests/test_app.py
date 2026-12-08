"""Unit tests for :mod:`academic_tools_mcp.app`.

Covers the lifespan sweeps, shared identifier resolution/trading, markdown
reader, pagination bounds, and OpenAlex/Crossref extraction helpers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from academic_tools_mcp import app, imports, routing, server
from academic_tools_mcp.net import clients
from academic_tools_mcp.providers import acl, openalex
from academic_tools_mcp.store import cache, stems
from academic_tools_mcp.tools import formatting
from tests.helpers.provider_fakes import make_acl_record, make_openalex_work, stub_async


class TestLifespanSweeps:
    @pytest.mark.asyncio
    async def test_lifespan_runs_sweeps_stamps_migrations_and_closes_clients(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        monkeypatch.setattr(cache, "gc_orphan_tmp_files", lambda: (calls.append("gc_tmp"), 0)[1])
        monkeypatch.setattr(cache, "gc_expired_negatives", lambda: (calls.append("gc_neg"), 0)[1])
        monkeypatch.setattr(cache, "gc_expired_positives", lambda: (calls.append("gc_pos"), 0)[1])
        monkeypatch.setattr(
            stems, "migrate_legacy_stems", lambda: (calls.append("mig_stems"), 0)[1]
        )
        monkeypatch.setattr(
            imports, "migrate_misrouted_arxiv", lambda: (calls.append("mig_arxiv"), 0)[1]
        )
        monkeypatch.setattr(imports, "migrate_acl_stems", lambda: (calls.append("mig_acl"), 0)[1])

        async def fake_aclose_all() -> None:
            calls.append("aclose_all")

        monkeypatch.setattr(clients, "aclose_all", fake_aclose_all)

        async with app._lifespan(app.mcp):
            calls.append("yielded")

        assert calls == [
            "gc_tmp",
            "gc_neg",
            "gc_pos",
            "mig_stems",
            "mig_arxiv",
            "mig_acl",
            "yielded",
            "aclose_all",
        ]
        assert (tmp_path / app._MIGRATION_STAMP).exists()

        # Second startup on the same CACHE_ROOT runs GC but skips legacy migrations.
        calls.clear()
        async with app._lifespan(app.mcp):
            calls.append("yielded")

        assert calls == ["gc_tmp", "gc_neg", "gc_pos", "yielded", "aclose_all"]


class TestCrossrefDateHelper:
    """Unit coverage for the shared app.crossref_date helper (used by both
    paper.py metadata formatting and search.py year extraction, so the two
    can't drift on whether `posted` counts)."""

    def test_reads_posted(self) -> None:
        assert app.crossref_date({"posted": {"date-parts": [[2025, 11, 3]]}}) == (
            2025,
            "2025-11-03",
        )

    def test_issued_wins_over_posted(self) -> None:
        work = {"issued": {"date-parts": [[2024]]}, "posted": {"date-parts": [[2023]]}}
        assert app.crossref_date(work) == (2024, "2024")

    def test_guards_malformed_date_parts(self) -> None:
        assert app.crossref_date({"issued": {"date-parts": None}}) == (None, None)
        assert app.crossref_date({"issued": {"date-parts": []}}) == (None, None)
        assert app.crossref_date({"issued": {"date-parts": [[None]]}}) == (None, None)
        assert app.crossref_date({"issued": {"date-parts": [[True, False, True]]}}) == (None, None)
        assert app.crossref_date({"issued": {"date-parts": [[2024, True, 3]]}}) == (2024, "2024")
        assert app.crossref_date({"issued": {"date-parts": [[2024, 5, False]]}}) == (
            2024,
            "2024-05",
        )
        assert app.crossref_date({}) == (None, None)


class TestOpenalexArxivId:
    """OpenAlex records a published work's arXiv preprint in ``ids.arxiv`` or in
    ``locations``; surfacing it as ``arxiv_id`` lets ``get_paper_metadata(doi)``
    bridge directly to arXiv-keyed tools (Papers with Code, ``convert_paper``'s
    HTML path, ``get_paper_versions``)."""

    @pytest.mark.asyncio
    async def test_extracts_bare_versionless_id_from_ids_arxiv(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "get_work",
            lambda doi, **kwargs: make_openalex_work(
                id="https://openalex.org/W2963403868",
                doi=f"https://doi.org/{doi}",
                ids={"arxiv": "https://arxiv.org/abs/1706.03762v2"},
            ),
        )

        result = await server.get_paper_metadata("10.5555/3295222.3295349")

        assert result["arxiv_id"] == "1706.03762"

    @pytest.mark.parametrize(
        "work",
        [
            {"doi": "https://doi.org/10.48550/arXiv.1706.03762"},
            {"primary_location": {"landing_page_url": "https://arxiv.org/abs/1706.03762v5"}},
            {"best_oa_location": {"pdf_url": "https://arxiv.org/pdf/1706.03762v1.pdf"}},
            {
                "locations": [
                    {"landing_page_url": "https://dl.acm.org/doi/10.5555/3295222.3295349"},
                    {"landing_page_url": "https://arxiv.org/abs/1706.03762v2"},
                ]
            },
            {"locations": [{"pdf_url": "http://arxiv.org/pdf/1706.03762"}]},
            {"locations": [{"doi": "https://doi.org/10.48550/arXiv.1706.03762"}]},
        ],
    )
    def test_extracts_from_doi_and_locations(self, work: dict[str, object]) -> None:
        assert app.openalex_arxiv_id(work) == "1706.03762"
        result = formatting.format_openalex_metadata(work, "10.5555/3295222.3295349")
        assert result["arxiv_id"] == "1706.03762"

    def test_ids_arxiv_takes_precedence_over_locations(self) -> None:
        work = {
            "ids": {"arxiv": "https://arxiv.org/abs/1706.03762v2"},
            "locations": [{"landing_page_url": "https://arxiv.org/abs/2301.00001v1"}],
        }
        assert app.openalex_arxiv_id(work) == "1706.03762"

    def test_preserves_old_style_archive_case(self) -> None:
        work = {"ids": {"arxiv": "https://arxiv.org/abs/math.GT/0309136v1"}}
        assert app.openalex_arxiv_id(work) == "math.GT/0309136"

    @pytest.mark.parametrize(
        "work",
        [
            {},
            {"doi": "https://doi.org/10.1038/nature12373"},
            {"ids": None, "locations": None, "primary_location": None, "best_oa_location": None},
            {"ids": {"arxiv": 12345}, "doi": ["not-a-str"]},
            {
                "primary_location": "not-a-dict",
                "best_oa_location": 42,
                "locations": [
                    None,
                    "not-a-dict",
                    {
                        "landing_page_url": "https://nature.com/articles/nature12373",
                        "pdf_url": "https://nature.com/articles/nature12373.pdf",
                        "doi": "https://doi.org/10.1038/nature12373",
                    },
                    {"landing_page_url": 99, "pdf_url": False, "doi": {}},
                ],
            },
        ],
    )
    def test_non_arxiv_and_malformed_fields_return_none(self, work: dict[str, object]) -> None:
        assert app.openalex_arxiv_id(work) is None


class TestPageBounds:
    @pytest.mark.parametrize(
        ("page", "page_size", "expected"),
        [
            (1, 10, (0, 10)),
            (2, 10, (10, 20)),
            (1, 1, (0, 1)),
            (5, 25, (100, 125)),
        ],
    )
    def test_half_open_slice_bounds(
        self, page: int, page_size: int, expected: tuple[int, int]
    ) -> None:
        assert app.page_bounds(page, page_size) == expected


class TestIsOpenalexTradedId:
    @pytest.mark.parametrize(
        "identifier",
        [
            "pmid:20079334",
            "20079334",
            "PMC1762313",
            "pmc1762313",
            "W4312223440",
            "https://openalex.org/W4312223440",
        ],
    )
    def test_recognizes_traded_shapes(self, identifier: str) -> None:
        assert app.is_openalex_traded_id(identifier) is True

    @pytest.mark.parametrize(
        "identifier",
        [
            "10.1038/nature12373",
            "2301.00001",
            "P16-1160",
            "W1",
            "my reading notes",
        ],
    )
    def test_rejects_non_traded_shapes(self, identifier: str) -> None:
        assert app.is_openalex_traded_id(identifier) is False


class TestResolvePaperIdentifier:
    @pytest.mark.asyncio
    async def test_trades_pmid_to_doi_and_forwards_force_refresh(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": "10.1234/traded", "openalex_id": "https://openalex.org/W1"},
        )

        resolved, err = await app.resolve_paper_identifier("pmid:20079334", force_refresh=True)

        assert resolved == "10.1234/traded"
        assert err is None
        assert calls == [(("pmid:20079334",), {"force_refresh": True})]

    @pytest.mark.asyncio
    async def test_trades_pmcid_without_doi_to_canonical_work_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmcid",
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
        )

        resolved, err = await app.resolve_paper_identifier("PMC1762313")

        assert resolved == "W4312223440"
        assert err is None

    @pytest.mark.asyncio
    async def test_missing_doi_and_work_id_returns_not_found(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(monkeypatch, openalex, "resolve_pmid", {"doi": None, "openalex_id": None})

        _, err = await app.resolve_paper_identifier("pmid:20079334")

        assert err is not None
        assert err["not_found"] is True
        assert "import_paper" in err["suggestion"]

    @pytest.mark.asyncio
    async def test_provider_error_is_enriched_with_trade_suggestion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"error": "OpenAlex 503", "retryable": True},
        )

        _, err = await app.resolve_paper_identifier("W4312223440")

        assert err is not None
        assert err["retryable"] is True
        assert "openalex.org" in err["suggestion"]

    @pytest.mark.asyncio
    async def test_trades_hosted_doi_to_anthology_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_async(monkeypatch, acl, "anthology_id_for_doi", "2026.tacl-1.1")

        resolved, err = await app.resolve_paper_identifier("10.1162/tacl.a.63")

        assert resolved == "2026.tacl-1.1"
        assert err is None

    @pytest.mark.asyncio
    async def test_passthrough_for_arxiv_and_unhosted_doi(self) -> None:
        assert await app.resolve_paper_identifier("2301.00001") == ("2301.00001", None)
        assert await app.resolve_paper_identifier("10.1038/nature12373") == (
            "10.1038/nature12373",
            None,
        )


class TestResolveDoiIdentifier:
    @pytest.mark.asyncio
    async def test_canonicalizes_doi_spellings(self) -> None:
        resolved, err = await app.resolve_doi_identifier(
            "https://doi.org/10.1038/Nature12373", subject="References"
        )
        assert resolved == "10.1038/nature12373"
        assert err is None

    @pytest.mark.asyncio
    async def test_trades_pmid_to_canonical_doi(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": "10.1038/Nature12373", "openalex_id": "https://openalex.org/W1"},
        )

        resolved, err = await app.resolve_doi_identifier("pmid:20079334", subject="References")

        assert resolved == "10.1038/nature12373"
        assert err is None

    @pytest.mark.asyncio
    async def test_doi_less_work_id_rejected_unless_allow_work_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "resolve_work_id",
            {"doi": None, "openalex_id": "https://openalex.org/W4312223440"},
        )

        _, err = await app.resolve_doi_identifier("W4312223440", subject="References")
        assert err is not None
        assert err["not_found"] is True
        assert "References are DOI-only" in err["error"]

        resolved, ok_err = await app.resolve_doi_identifier(
            "W4312223440", subject="Citations", allow_work_id=True
        )
        assert resolved == "W4312223440"
        assert ok_err is None

    @pytest.mark.asyncio
    async def test_anthology_id_trades_to_doi_or_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_async(
            monkeypatch,
            acl,
            "get_paper",
            make_acl_record(doi="10.18653/v1/2023.acl-long.1"),
        )
        resolved, err = await app.resolve_doi_identifier("2023.acl-long.1", subject="References")
        assert resolved == "10.18653/v1/2023.acl-long.1"
        assert err is None

        stub_async(monkeypatch, acl, "get_paper", make_acl_record(doi=None))
        _, no_doi_err = await app.resolve_doi_identifier("W04-1013", subject="References")
        assert no_doi_err is not None
        assert no_doi_err["not_found"] is True
        assert "has no DOI" in no_doi_err["error"]

        stub_async(
            monkeypatch,
            acl,
            "get_paper",
            {"error": "ACL Anthology timeout", "retryable": True},
        )
        _, transient_err = await app.resolve_doi_identifier("W04-1013", subject="References")
        assert transient_err is not None
        assert transient_err["retryable"] is True
        assert "Retry" in transient_err["suggestion"]

    @pytest.mark.asyncio
    async def test_rejects_non_doi(self) -> None:
        _, err = await app.resolve_doi_identifier("2301.00001", subject="Updates")
        assert err is not None
        assert err["not_found"] is True
        assert "Updates are DOI-only" in err["error"]


class TestReadMarkdown:
    @pytest.mark.asyncio
    async def test_reads_and_scans_cached_markdown(self) -> None:
        target = routing.resolve_target("2301.00001")
        md_path = stems.markdown_path(target["namespace"], target["canonical"])
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Title\n\nBody text.", encoding="utf-8")

        out = await app.read_markdown("2301.00001", lambda text: len(text.splitlines()))

        assert isinstance(out, tuple)
        resolved_target, line_count = out
        assert resolved_target["canonical"] == target["canonical"]
        assert line_count == 3

    @pytest.mark.asyncio
    async def test_missing_file_returns_not_converted_error(self) -> None:
        out = await app.read_markdown("2301.99999", lambda text: text)

        assert isinstance(out, dict)
        assert "not converted yet" in out["error"].lower()
        assert app.PIPELINE_CHAIN in out["suggestion"]

    @pytest.mark.asyncio
    async def test_invalid_utf8_degrades_to_not_converted_error(self) -> None:
        target = routing.resolve_target("2301.00002")
        md_path = stems.markdown_path(target["namespace"], target["canonical"])
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_bytes(b"\xff\xfe\x00\x80")

        out = await app.read_markdown("2301.00002", lambda text: text)

        assert isinstance(out, dict)
        assert "not converted yet" in out["error"].lower()

    @pytest.mark.asyncio
    async def test_os_error_mid_read_degrades_to_not_converted_error(self) -> None:
        target = routing.resolve_target("2301.00003")
        md_path = stems.markdown_path(target["namespace"], target["canonical"])
        # A directory at the markdown path exists() == True, then raises IsADirectoryError.
        md_path.mkdir(parents=True, exist_ok=True)

        out = await app.read_markdown("2301.00003", lambda text: text)

        assert isinstance(out, dict)
        assert "not converted yet" in out["error"].lower()

    @pytest.mark.asyncio
    async def test_returns_trade_error_directly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"error": "No work found for PMID: 99999999", "not_found": True},
        )

        out = await app.read_markdown("pmid:99999999", lambda text: text)

        assert isinstance(out, dict)
        assert out["not_found"] is True
        assert "pubmed.ncbi.nlm.nih.gov" in out["suggestion"]


class TestOpenalexPmidAndPmcid:
    @pytest.mark.parametrize(
        ("work", "expected"),
        [
            ({"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"}}, "20079334"),
            ({"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/42"}}, "42"),
            ({"ids": {"pmid": ""}}, None),
            ({"ids": {"pmid": "not-digits"}}, None),
            ({"ids": {"pmid": 12345}}, None),
            ({"ids": None}, None),
            ({}, None),
        ],
    )
    def test_openalex_pmid(self, work: dict[str, object], expected: str | None) -> None:
        assert app.openalex_pmid(work) == expected

    @pytest.mark.parametrize(
        ("work", "expected"),
        [
            (
                {"ids": {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313"}},
                "PMC1762313",
            ),
            ({"ids": {"pmcid": "pmc1762313"}}, "PMC1762313"),
            ({"ids": {"pmcid": ""}}, None),
            ({"ids": {"pmcid": "1762313"}}, None),
            ({"ids": {"pmcid": 12345}}, None),
            ({"ids": None}, None),
            ({}, None),
        ],
    )
    def test_openalex_pmcid(self, work: dict[str, object], expected: str | None) -> None:
        assert app.openalex_pmcid(work) == expected


class TestFormatOpenalexWorkTriage:
    def test_extracts_full_triage_slice(self) -> None:
        work = make_openalex_work(
            id="https://openalex.org/W42",
            doi="https://doi.org/10.1038/Nature12373",
            ids={
                "pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334",
                "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313",
                "arxiv": "https://arxiv.org/abs/1706.03762v2",
            },
            title="Triage Paper",
            publication_year=2024,
            cited_by_count=99,
            open_access={"is_oa": True},
            authorships=[
                {"author": {"display_name": "Ada Lovelace"}},
                {"author": {"display_name": "Charles Babbage"}},
            ],
        )

        assert app.format_openalex_work_triage(work) == {
            "doi": "10.1038/Nature12373",
            "openalex_id": "https://openalex.org/W42",
            "pmid": "20079334",
            "pmcid": "PMC1762313",
            "arxiv_id": "1706.03762",
            "title": "Triage Paper",
            "first_author": "Ada Lovelace",
            "author_count": 2,
            "publication_year": 2024,
            "cited_by_count": 99,
            "is_oa": True,
        }

    def test_guards_missing_and_malformed_nested_fields(self) -> None:
        out = app.format_openalex_work_triage(
            {"doi": 123, "authorships": None, "open_access": "bad", "ids": "bad"}
        )

        assert out["doi"] is None
        assert out["first_author"] is None
        assert out["author_count"] == 0
        assert out["is_oa"] is None
        assert out["pmid"] is None
        assert out["pmcid"] is None
        assert out["arxiv_id"] is None

    @pytest.mark.parametrize("bad_authorships", [["not a dict"], [{"author": None}]])
    def test_malformed_authorship_entries_degrade_cleanly(self, bad_authorships) -> None:
        out = app.format_openalex_work_triage({"authorships": bad_authorships})
        assert out["first_author"] is None


class TestResolvePaperTargetAndTrades:
    @pytest.mark.asyncio
    async def test_resolve_paper_target_returns_target_or_error(self, monkeypatch) -> None:
        stub_async(monkeypatch, openalex, "resolve_pmid", {"doi": "10.1038/x", "openalex_id": "W1"})
        res = await app.resolve_paper_target("pmid:20079334")
        assert isinstance(res, tuple)
        resolved, target = res
        assert resolved == "10.1038/x"
        assert target["canonical"] == "10.1038/x"

        stub_async(
            monkeypatch, openalex, "resolve_pmid", {"error": "No work found", "not_found": True}
        )
        err = await app.resolve_paper_target("pmid:99999999")
        assert isinstance(err, dict) and "error" in err

    def test_openalex_refresh_needed(self) -> None:
        assert (
            app.openalex_refresh_needed("W123456789", was_non_doi=True, force_refresh=True) is False
        )
        assert (
            app.openalex_refresh_needed("10.1038/x", was_non_doi=True, force_refresh=True) is True
        )
        assert (
            app.openalex_refresh_needed("W123456789", was_non_doi=False, force_refresh=True) is True
        )
        assert (
            app.openalex_refresh_needed("10.1038/x", was_non_doi=False, force_refresh=False)
            is False
        )

    @pytest.mark.asyncio
    async def test_prebatch_openalex_trades_batches_buckets_gt_1_only(self, monkeypatch) -> None:
        batch_calls = stub_async(monkeypatch, openalex, "resolve_pmids_batch", {})
        work_batch_calls = stub_async(monkeypatch, openalex, "resolve_work_ids_batch", {})

        prebatched = await app.prebatch_openalex_trades(
            ["pmid:1", "pmid:2", "openalex:W1", "10.1038/x"], force_refresh=True
        )
        assert prebatched == {"pmid:1", "pmid:2"}
        assert len(batch_calls) == 1
        assert batch_calls[0][0] == (["pmid:1", "pmid:2"],)
        assert batch_calls[0][1] == {"force_refresh": True}
        assert work_batch_calls == []

    @pytest.mark.asyncio
    async def test_read_markdown_reads_utf8_under_c_locale(self) -> None:
        from academic_tools_mcp.store import stems
        from tests.helpers.conversion_fakes import c_ctype_locale

        md_path = stems.markdown_path("arxiv", "2301.00001")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Café\n\nSchrödinger — αβγ\n", encoding="utf-8")

        with c_ctype_locale():
            res = await app.read_markdown("2301.00001", lambda text: text)
        assert isinstance(res, tuple)
        assert "Schrödinger" in res[1]
