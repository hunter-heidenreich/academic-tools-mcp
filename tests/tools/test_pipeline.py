"""Tool-layer tests for tools/pipeline.py, at the MCP boundary.

The regression half covers three contracts the read tools
(get_paper_sections / get_paper_section) must honour but didn't:

  #1 markdown is read UTF-8 even under a non-UTF-8 host locale,
  #2 a markdown file unlinked by a concurrent force_refresh cascade
     surfaces a clean error instead of an uncaught FileNotFoundError,
  #4 convert_paper strips cache filesystem paths from its *error*
     responses, not just its success responses.

The rest drives each tool through ``server.<name>`` — the shape an agent
actually receives. Everything below the tool layer is faked: the providers'
``download_pdf`` and ``papers.convert_pdf`` return canned payloads, and
markdown/section state is seeded straight into the cache.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from academic_tools_mcp import imports, papers, routing, server
from academic_tools_mcp.providers import acl, arxiv, biorxiv, openalex, pmc
from academic_tools_mcp.store import cache, stems
from academic_tools_mcp.tools import pipeline, search
from tests.helpers.conversion_fakes import (
    c_ctype_locale as _c_ctype_locale,
    seed_index as _seed_index,
    seed_markdown as _seed_markdown,
    seed_pdf as _seed_pdf,
)
from tests.helpers.provider_fakes import stub_async, stub_async_fail

_NON_ASCII_MD = "## Café\n\nrésumé naïve coöperate ☃ — αβγ\n"


# ---------------------------------------------------------------------------
# #1 — non-UTF-8 host locale must not break the markdown read
# ---------------------------------------------------------------------------


class TestNonUtf8Reads:
    @pytest.mark.asyncio
    async def test_get_paper_sections_reads_non_utf8(self, isolated_cache):
        # No sections cache seeded → get_paper_sections must read+parse the
        # markdown, which is where the encoding-less read bit.
        ident = "non-utf8-sections"
        target = routing.resolve_target(ident)
        _seed_markdown(target["namespace"], target["canonical"], _NON_ASCII_MD)

        with _c_ctype_locale():
            result = await pipeline.get_paper_sections(ident)

        assert "error" not in result, result
        assert result["total_sections"] == 1
        assert result["sections"][0]["title"] == "Café"


# ---------------------------------------------------------------------------
# #2 — a markdown unlinked by a concurrent cascade is a clean error, not a crash
# ---------------------------------------------------------------------------


class TestConcurrentUnlink:
    @pytest.mark.asyncio
    async def test_get_paper_sections_survives_concurrent_unlink(self, isolated_cache):
        # get_paper_sections checks md_path.exists() *before* acquiring the
        # per-paper lock, then reads under it. A concurrent force_refresh
        # cascade that wins the lock and unlinks the file in that gap must
        # not raise FileNotFoundError.
        ident = "race-sections"
        target = routing.resolve_target(ident)
        ns, canonical = target["namespace"], target["canonical"]
        md_path = _seed_markdown(ns, canonical, "## A\n\nbody\n")

        # Hold the paper's lock so the tool blocks after its outer exists()
        # check (which sees the file) and before its read.
        lock = papers.sections_lock(ns, canonical)
        await lock.acquire()

        task = asyncio.create_task(pipeline.get_paper_sections(ident))
        await asyncio.sleep(0)  # let the task reach the lock acquisition

        md_path.unlink()  # simulate the cascade delete
        lock.release()

        result = await task  # pre-fix: FileNotFoundError; post-fix: clean error
        assert "error" in result
        assert "not converted" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_get_paper_section_clean_error_when_markdown_vanishes(
        self, isolated_cache, monkeypatch
    ):
        # get_paper_section has no await between its exists() check and the
        # read, so the unlink race isn't exploitable in single-threaded
        # asyncio — but the read must still degrade to a clean error rather
        # than an uncaught FileNotFoundError if the file is gone at read time.
        ident = "race-section"
        target = routing.resolve_target(ident)
        md_path = _seed_markdown(target["namespace"], target["canonical"], "## A\n\nbody\n")

        real_read_text = Path.read_text

        def _vanished(self, *args, **kwargs):
            if self == md_path:
                raise FileNotFoundError(self)
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _vanished)

        result = await pipeline.get_paper_section(ident, "A")
        assert "error" in result
        assert "not converted" in result["error"].lower()

        md_result = await pipeline.get_paper_markdown(ident)
        assert "error" in md_result
        assert "not converted" in md_result["error"].lower()


# ---------------------------------------------------------------------------
# #4 — convert_paper must strip internal paths from error responses too
# ---------------------------------------------------------------------------


class TestConvertErrorStripsPaths:
    @pytest.mark.asyncio
    async def test_convert_paper_strips_paths_on_error(self, isolated_cache, monkeypatch):
        ident = "strip-error"
        _seed_pdf("manual", ident)
        stub_async(
            monkeypatch,
            papers,
            "convert_pdf",
            {
                "error": "boom",
                "retryable": False,
                "markdown_path": "/secret/cache/x.md",
                "path": "/secret/cache/x.pdf",
            },
        )

        result = await pipeline.convert_paper(ident)
        assert "error" in result
        assert "markdown_path" not in result
        assert "path" not in result


class TestAFullDiskReachesTheAgentAsAnErrorDict:
    """End to end for the markdown write, which had no handler at all.

    It used to raise past the tool layer, so the agent got a protocol error
    naming an internal path instead of a response it could branch on. Driven
    through the real tools, since the contract being tested belongs to them.
    """

    @pytest.mark.asyncio
    async def test_import_paper_returns_a_response_not_an_exception(
        self, isolated_cache, tmp_path, full_disk
    ):
        source = tmp_path / "paper.md"
        source.write_text("## A\n\nbody\n", encoding="utf-8")

        result = await pipeline.import_paper(str(source), "full-disk")

        assert result["retryable"] is True
        assert "error" in result
        assert "markdown_path" not in result
        assert str(isolated_cache) not in result["error"], "no cache path crosses the boundary"

    @pytest.mark.asyncio
    async def test_convert_paper_adds_the_suggestion_it_owes(
        self, isolated_cache, monkeypatch, full_disk
    ):
        """A conversion that produced markdown it cannot store is still a
        conversion failure, so it lands in `convert_paper`'s error contract:
        `retryable` and `conversion_mode` from the writer, `suggestion` from
        the tool layer."""
        stub_async(monkeypatch, arxiv, "get_html", {"markup": _RENDERING})
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the PDF converter must not run")

        result = await pipeline.convert_paper("arXiv:2301.00001")

        assert result["retryable"] is True
        assert result["conversion_mode"] == "html"
        assert result["suggestion"], "every convert_paper error owes a suggestion"
        assert "markdown_path" not in result


# ---------------------------------------------------------------------------
# download_pdf — the tool, not the private dispatcher
# ---------------------------------------------------------------------------


class TestDownloadPdfTool:
    @pytest.mark.asyncio
    async def test_success_reports_size_and_cached_but_never_the_path(
        self, isolated_cache, monkeypatch
    ):
        """`path` is stripped by `_strip_internal_paths` so cache layout never leaks."""
        stub_async(
            monkeypatch,
            arxiv,
            "download_pdf",
            {"path": "/cache/arxiv/pdfs/x.pdf", "size_bytes": 99, "cached": False},
        )

        result = await pipeline.download_pdf("2301.00001")

        assert result["size_bytes"] == 99
        assert result["cached"] is False
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_acl_extra_fields_survive_the_strip(self, isolated_cache, monkeypatch):
        """`anthology_id` / `pdf_url` are upstream facts, not cache paths."""
        stub_async(
            monkeypatch,
            acl,
            "download_pdf",
            {
                "path": "/cache/acl_anthology/pdfs/x.pdf",
                "size_bytes": 5,
                "cached": True,
                "anthology_id": "P16-1160",
                "pdf_url": "https://aclanthology.org/P16-1160.pdf",
            },
        )

        result = await pipeline.download_pdf("10.18653/v1/P16-1160")

        assert result["anthology_id"] == "P16-1160"
        assert result["pdf_url"].startswith("https://")
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_the_flags_reach_the_provider(self, isolated_cache, monkeypatch):
        calls = stub_async(
            monkeypatch,
            arxiv,
            "download_pdf",
            {"path": "/x.pdf", "size_bytes": 1, "cached": True},
        )

        await pipeline.download_pdf("arXiv:2301.00001", force_refresh=True)

        assert calls == [(("arXiv:2301.00001",), {"force_refresh": True})]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "expected_in", "expected_not_in", "exact_suggestion"),
        [
            pytest.param(
                {"error": "No PDF link found for arXiv ID: 2301.00001", "retryable": False},
                "import_paper",
                None,
                None,
                id="definitive-points-at-import",
            ),
            pytest.param(
                {"error": "arXiv server error (HTTP 503).", "retryable": True},
                "retry",
                "import_paper",
                None,
                id="transient-says-retry",
            ),
            pytest.param(
                {
                    "error": "Open-access PDF not found",
                    "retryable": False,
                    "suggestion": "Ask the publisher.",
                },
                None,
                None,
                "Ask the publisher.",
                id="provider-suggestion-preserved",
            ),
        ],
    )
    async def test_error_suggestions(
        self, isolated_cache, monkeypatch, payload, expected_in, expected_not_in, exact_suggestion
    ):
        """`enrich_error` supplies missing recovery advice without overriding the provider."""
        stub_async(monkeypatch, arxiv, "download_pdf", payload)

        result = await pipeline.download_pdf("2301.00001")

        assert result["retryable"] is payload["retryable"]
        if exact_suggestion is not None:
            assert result["suggestion"] == exact_suggestion
        if expected_in is not None:
            assert expected_in in result["suggestion"].lower()
        if expected_not_in is not None:
            assert expected_not_in not in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_generic_doi_is_refused_with_both_escape_hatches(self, isolated_cache):
        result = await pipeline.download_pdf("10.1234/generic")

        assert "Cannot auto-download" in result["error"]
        assert "allow_oa_url=True" in result["suggestion"]
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"error": "boom", "retryable": True, "cached": False}, id="error-result"),
            pytest.param({"path": "/x.pdf", "size_bytes": 1}, id="missing-cached-flag"),
        ],
    )
    async def test_no_cascade_guard(self, isolated_cache, monkeypatch, payload):
        """Errors and results lacking an explicit ``cached=False`` never cascade."""
        stub_async(monkeypatch, arxiv, "download_pdf", payload)
        md_path = _seed_markdown("arxiv", "2301.00001", "# Keep me\n")

        result = await pipeline.download_pdf("2301.00001", force_refresh=True)

        assert "cascaded_invalidated" not in result
        assert md_path.read_text() == "# Keep me\n"


# ---------------------------------------------------------------------------
# convert_paper — the failure advice, chosen per cause
# ---------------------------------------------------------------------------


class TestConvertPaperTool:
    @pytest.mark.asyncio
    async def test_success_shape_without_the_markdown_path(self, isolated_cache, monkeypatch):
        _seed_pdf("manual", "conv-ok")
        calls = stub_async(
            monkeypatch,
            papers,
            "convert_pdf",
            {
                "markdown_path": "/cache/manual/markdown/conv-ok.md",
                "sections": [{"index": 0, "title": "A", "h3s": [], "approx_tokens": 4}],
                "sections_detected": True,
                "cached": False,
                "conversion_mode": "full",
            },
        )

        result = await pipeline.convert_paper("conv-ok", force_refresh=True, mode="fast")

        assert result["conversion_mode"] == "full"
        assert result["sections_detected"] is True
        assert result["total_approx_tokens"] == 4
        assert result["cached"] is False
        assert "markdown_path" not in result
        assert calls[0][1] == {"force_refresh": True, "mode": "fast"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body", [None, b"", b"<html>not a pdf</html>"], ids=["absent", "empty", "not-a-pdf"]
    )
    async def test_an_unusable_pdf_is_a_miss_not_a_conversion(
        self, isolated_cache, monkeypatch, body
    ):
        """`is_usable_pdf`, not `exists()`: a 0-byte or HTML leftover is a miss."""
        if body is not None:
            _seed_pdf("manual", "conv-bad", body)
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the converter must not be reached")

        result = await pipeline.convert_paper("conv-bad")

        assert "PDF not cached" in result["error"]
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ident", "mode", "payload", "expected_in", "expected_not_in"),
        [
            pytest.param(
                "conv-busy",
                "full",
                {
                    "error": "Another conversion is in progress.",
                    "retryable": True,
                    "busy": True,
                    "conversion_mode": "full",
                    "in_progress": {"namespace": "manual", "canonical": "other"},
                },
                ("mode='fast'",),
                (),
                id="busy-offers-fast",
            ),
            pytest.param(
                "conv-slow",
                "full",
                {
                    "error": "PDF conversion timed out after 1800s. Increase PDF_CONVERT_TIMEOUT",
                    "retryable": False,
                    "timed_out": True,
                    "timeout_seconds": 1800,
                    "conversion_mode": "full",
                },
                ("mode='fast'",),
                (),
                id="full-timeout-offers-fast",
            ),
            pytest.param(
                "conv-fast-slow",
                "fast",
                {
                    "error": (
                        "Fast PDF extraction timed out after 120s. "
                        "Increase PDF_FAST_CONVERT_TIMEOUT"
                    ),
                    "retryable": False,
                    "timed_out": True,
                    "timeout_seconds": 120,
                    "conversion_mode": "fast",
                },
                ("mode='full'", "PDF_FAST_CONVERT_TIMEOUT"),
                ("corrupt",),
                id="fast-timeout-offers-full",
            ),
            pytest.param(
                "conv-nospawn",
                "fast",
                {
                    "error": "Could not start fast PDF extractor subprocess: [Errno 2] pdftotext",
                    "retryable": False,
                    "conversion_mode": "fast",
                    "pdf_size_mb": 1.2,
                },
                ("Read the error above", "import_paper"),
                (),
                id="missing-converter",
            ),
        ],
    )
    async def test_error_suggestions(
        self, isolated_cache, monkeypatch, ident, mode, payload, expected_in, expected_not_in
    ):
        """Each conversion failure cause receives tailored recovery advice."""
        _seed_pdf("manual", ident)
        stub_async(monkeypatch, papers, "convert_pdf", payload)

        result = await pipeline.convert_paper(ident, mode=mode)

        assert result["retryable"] is payload["retryable"]
        for needle in expected_in:
            assert needle in result["suggestion"]
        for forbidden in expected_not_in:
            assert forbidden not in result["suggestion"].lower()


# ---------------------------------------------------------------------------
# get_paper_sections / get_paper_section — the read tools' own contracts
# ---------------------------------------------------------------------------


class TestGetPaperSectionsTool:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["full", "fast", "imported", None])
    async def test_the_provenance_of_the_markdown_is_reported(self, isolated_cache, mode):
        """The sections_note tells the agent to re-convert a fast extraction.

        It cannot act on that without knowing which mode produced the text, and
        the index has recorded it all along.
        """
        ident = f"prov-{mode}"
        target = routing.resolve_target(ident)
        _seed_index(target["namespace"], target["canonical"], "## A\n\nbody\n", mode)

        result = await pipeline.get_paper_sections(ident)

        assert result["conversion_mode"] == mode

    @pytest.mark.asyncio
    async def test_total_approx_tokens_sums_the_sections(self, isolated_cache):
        ident = "totals"
        target = routing.resolve_target(ident)
        _seed_index(
            target["namespace"], target["canonical"], "## A\n\nalpha\n\n## B\n\nbeta\n", "full"
        )

        result = await pipeline.get_paper_sections(ident)

        assert result["total_sections"] == 2
        assert result["total_approx_tokens"] == sum(s["approx_tokens"] for s in result["sections"])

    @pytest.mark.asyncio
    async def test_force_refresh_reaches_the_index(self, isolated_cache):
        """The flag drops the index; the re-parse must agree with the markdown."""
        ident = "refresh-sections"
        target = routing.resolve_target(ident)
        ns, canonical = target["namespace"], target["canonical"]
        _seed_index(ns, canonical, "## A\n\nbody\n", "full")
        # Rewrite the markdown *and* re-stamp the stale checksum, so only an
        # actual drop can produce the new title.
        _seed_markdown(ns, canonical, "## B\n\nbody\n")
        entry = cache.get(ns, "sections", stems.sections_key(canonical))
        entry["markdown_checksum"] = stems.checksum_text("## B\n\nbody\n")
        cache.put(ns, "sections", stems.sections_key(canonical), entry)

        stale = await pipeline.get_paper_sections(ident)
        assert stale["sections"][0]["title"] == "A"

        fresh = await pipeline.get_paper_sections(ident, force_refresh=True)
        assert fresh["sections"][0]["title"] == "B"
        assert fresh["conversion_mode"] == "full"


class TestGetPaperSectionTool:
    @pytest.mark.asyncio
    async def test_an_unconverted_paper_gets_the_pipeline_chain(self, isolated_cache):
        result = await pipeline.get_paper_section("never-converted", "0")

        assert "not converted" in result["error"].lower()
        assert "convert_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_paging_threads_offset_and_max_chars(self, isolated_cache):
        ident = "pager"
        target = routing.resolve_target(ident)
        body = "x" * 100
        _seed_markdown(target["namespace"], target["canonical"], f"## A\n\n{body}\n")

        first = await pipeline.get_paper_section(ident, "A", max_chars=40)
        assert first["chars_returned"] == 40
        assert first["total_chars"] == 100
        assert first["has_more"] is True

        rest = await pipeline.get_paper_section(
            ident, "A", offset=first["next_offset"], max_chars=100
        )
        assert first["content"] + rest["content"] == body
        assert rest["has_more"] is False
        assert rest["next_offset"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ident", "markdown", "query", "expected_error"),
        [
            pytest.param("oor", "## A\n\nbody\n", "7", "out of range", id="out-of-range"),
            pytest.param(
                "ambig",
                "## Results\n\na\n\n## Results\n\nb\n",
                "Results",
                "Ambiguous",
                id="ambiguous-title",
            ),
        ],
    )
    async def test_invalid_section_lookup_errors(
        self, isolated_cache, ident, markdown, query, expected_error
    ):
        target = routing.resolve_target(ident)
        _seed_markdown(target["namespace"], target["canonical"], markdown)

        result = await pipeline.get_paper_section(ident, query)

        assert expected_error in result["error"]

    @pytest.mark.asyncio
    async def test_an_exact_title_beats_a_longer_one_containing_it(self, isolated_cache):
        """A title read straight off ``get_paper_sections`` has to resolve.

        Substring matching alone dead-ends the advertised
        ``get_paper_section(identifier, index_or_title)`` chain on the commonest
        heading pair there is.
        """
        ident = "exact"
        target = routing.resolve_target(ident)
        _seed_markdown(
            target["namespace"], target["canonical"], "## Results\n\na\n\n## Results II\n\nb\n"
        )

        result = await pipeline.get_paper_section(ident, "Results")

        assert result["title"] == "Results"
        assert result["content"] == "a"


class TestGetPaperMarkdownTool:
    @pytest.mark.asyncio
    async def test_an_unconverted_paper_gets_the_pipeline_chain(self, isolated_cache):
        result = await pipeline.get_paper_markdown("never-converted")

        assert "not converted" in result["error"].lower()
        assert "convert_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_reads_full_markdown_and_pages_by_offset(self, isolated_cache):
        ident = "full-md"
        target = routing.resolve_target(ident)
        markdown = "## Intro\n\nAlpha body.\n\n## Methods\n\nBeta body.\n"
        _seed_markdown(target["namespace"], target["canonical"], markdown)

        full = await pipeline.get_paper_markdown(ident)
        assert full["content"] == markdown.strip()
        assert full["has_more"] is False
        assert full["next_offset"] is None

        first = await pipeline.get_paper_markdown(ident, max_chars=15)
        assert first["chars_returned"] == 15
        assert first["has_more"] is True
        rest = await pipeline.get_paper_markdown(ident, offset=first["next_offset"], max_chars=1000)
        assert first["content"] + rest["content"] == markdown.strip()
        assert rest["has_more"] is False
        assert rest["next_offset"] is None

    @pytest.mark.asyncio
    async def test_offset_beyond_document_length_returns_error(self, isolated_cache):
        ident = "md-oor"
        target = routing.resolve_target(ident)
        _seed_markdown(target["namespace"], target["canonical"], "## A\n\nbody\n")

        result = await pipeline.get_paper_markdown(ident, offset=999)

        assert "beyond document length" in result["error"]


# ---------------------------------------------------------------------------
# import_paper — extension routing and the slimmed markdown response
# ---------------------------------------------------------------------------


class TestImportPaperExtensions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["notes.txt", "paper", "archive.pdf.gz"])
    async def test_an_unsupported_extension_is_rejected_before_any_work(
        self, isolated_cache, tmp_path, monkeypatch, name
    ):
        """Rejected on the extension alone — nothing is routed, nothing written.

        The advice belongs in `suggestion`, not jammed into `error`: agents
        branch on the former.
        """

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("import must not be attempted")

        monkeypatch.setattr(imports, "import_local_pdf", boom)
        monkeypatch.setattr(imports, "import_markdown", boom)

        source = tmp_path / name
        source.write_text("hello\n")

        result = await pipeline.import_paper(str(source), "ext-check")

        assert "Unsupported file extension" in result["error"]
        assert ".md/.markdown" in result["suggestion"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", [".md", ".markdown", ".MD", ".Markdown"])
    async def test_markdown_routes_on_the_lowercased_suffix(self, isolated_cache, tmp_path, suffix):
        source = tmp_path / f"paper{suffix}"
        source.write_text("## A\n\nbody\n\n## B\n\nmore\n", encoding="utf-8")

        result = await pipeline.import_paper(str(source), f"md{suffix}")

        assert result["section_count"] == 2
        assert "sections" not in result
        assert "markdown_path" not in result

    @pytest.mark.asyncio
    async def test_an_uppercase_pdf_still_routes_to_the_pdf_branch(self, isolated_cache, tmp_path):
        source = tmp_path / "paper.PDF"
        source.write_bytes(b"%PDF-1.4 stub")

        result = await pipeline.import_paper(str(source), "upper-pdf")

        assert result["cached"] is False
        assert result["size_bytes"] > 0
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_a_cached_markdown_hit_is_slimmed_too(self, isolated_cache, tmp_path):
        """The cached branch also returns `sections`, so it needs the same slim.

        An agent that feature-detects `section_count` is an agent the response
        shape has failed.
        """
        source = tmp_path / "paper.md"
        source.write_text("## A\n\nbody\n", encoding="utf-8")

        first = await pipeline.import_paper(str(source), "md-cached")
        second = await pipeline.import_paper(str(source), "md-cached")

        assert first["cached"] is False
        assert second["cached"] is True
        assert second["section_count"] == first["section_count"] == 1
        assert "sections" not in second

    @pytest.mark.asyncio
    async def test_an_import_error_passes_through_unslimmed(self, isolated_cache, tmp_path):
        result = await pipeline.import_paper(str(tmp_path / "missing.md"), "gone")

        assert "error" in result
        assert "section_count" not in result

    @pytest.mark.asyncio
    async def test_the_echoed_identifier_is_the_cache_key(self, isolated_cache, tmp_path):
        source = tmp_path / "paper.md"
        source.write_text("## A\n\nbody\n", encoding="utf-8")

        result = await pipeline.import_paper(str(source), "arXiv:2301.00001v2")

        assert result["identifier"] == "2301.00001v2"
        assert result["namespace"] == "arxiv"


# ---------------------------------------------------------------------------
# PMID identity across the pipeline
# ---------------------------------------------------------------------------


class TestPipelineToolsAcceptPmids:
    """A PMID names the same artifact its DOI does, at every pipeline entry.

    ``import_paper`` is the one that has to hold for the others to mean
    anything: it is the writer, so a spelling it files under and the readers
    trade away is an import nothing can read back.
    """

    DOI = "10.1234/example"

    @pytest.fixture(autouse=True)
    def _resolve(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": self.DOI, "openalex_id": "https://openalex.org/W1"},
        )

    @staticmethod
    def _markdown(tmp_path):
        source = tmp_path / "paper.md"
        source.write_text("# Intro\n\nthe body\n", encoding="utf-8")
        return source

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "spelling",
        ["pmid:20079334", "20079334", "https://pubmed.ncbi.nlm.nih.gov/20079334/"],
    )
    async def test_import_paper_files_a_pmid_under_the_resolved_doi(
        self, isolated_cache, tmp_path, spelling
    ):
        """The echoed identifier is the cache key, and for a PMID that is the DOI."""
        result = await pipeline.import_paper(str(self._markdown(tmp_path)), spelling)

        assert result["identifier"] == self.DOI
        assert result["namespace"] == "manual"

    @pytest.mark.asyncio
    async def test_a_pmid_import_reads_back_under_either_spelling(self, isolated_cache, tmp_path):
        """Writer and readers agree on one key, so the chain does not dead-end."""
        await pipeline.import_paper(str(self._markdown(tmp_path)), "pmid:20079334")

        sections = await pipeline.get_paper_sections("20079334")
        assert sections["total_sections"] == 1
        assert sections["conversion_mode"] == "imported"

        md = await pipeline.get_paper_markdown("20079334")
        assert md["content"] == "# Intro\n\nthe body"

        hits = await search.find_in_paper("pmid:20079334", "the body")
        assert hits["paper_identifier"] == self.DOI
        assert hits["result_count"] == 1

    @pytest.mark.asyncio
    async def test_an_import_orphaned_under_a_pmid_stem_is_repaired_on_resolve(
        self, isolated_cache
    ):
        """The lazy migration: an older build's PMID-keyed import becomes readable."""
        _seed_index("manual", "pmid:20079334", "# Intro\n\nstranded\n", "imported")

        sections = await pipeline.get_paper_sections("pmid:20079334")

        assert sections["conversion_mode"] == "imported"
        assert stems.markdown_path("manual", self.DOI).exists()

    @pytest.mark.asyncio
    async def test_a_failed_pmid_lookup_writes_nothing(self, isolated_cache, tmp_path, monkeypatch):
        """An unresolvable PMID is an error, never a fallback to a manual label."""
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"error": "No work found for PMID: 20079334", "not_found": True},
        )

        result = await pipeline.import_paper(str(self._markdown(tmp_path)), "pmid:20079334")

        assert result["not_found"] is True
        assert not stems.markdown_path("manual", "pmid:20079334").exists()


# ---------------------------------------------------------------------------
# convert_paper: arXiv's HTML rendering first
# ---------------------------------------------------------------------------

_RENDERING = (
    '<article class="ltx_document"><section>'
    '<h2 class="ltx_title ltx_title_section">1 Intro</h2><p>Body.</p></section></article>'
)


_JATS = (
    "<article><front><article-meta><title-group><article-title>T</article-title>"
    "</title-group></article-meta></front><body><sec><title>Introduction</title>"
    "<p>Body.</p></sec></body></article>"
)
_BIORXIV_DOI = "10.1101/2024.01.01.573838"


@dataclass(frozen=True)
class _NativeMarkupSpec:
    name: str
    provider: Any
    getter: str
    identifier: str
    canonical: str
    namespace: str
    markup: str
    mode: str
    expected_title: str
    transient_hint: str
    download_provider: Any | None = None


_ARXIV_HTML_SPEC = _NativeMarkupSpec(
    name="arxiv_html",
    provider=arxiv,
    getter="get_html",
    identifier="arXiv:2301.00001",
    canonical="2301.00001",
    namespace="arxiv",
    markup=_RENDERING,
    mode="html",
    expected_title="1 Intro",
    transient_hint="download_pdf",
    download_provider=arxiv,
)
_BIORXIV_JATS_SPEC = _NativeMarkupSpec(
    name="biorxiv_jats",
    provider=biorxiv,
    getter="get_jats",
    identifier=f"doi:{_BIORXIV_DOI}",
    canonical=_BIORXIV_DOI,
    namespace="biorxiv",
    markup=_JATS,
    mode="jats",
    expected_title="Introduction",
    transient_hint="bioRxiv's JATS full text is temporarily unavailable",
    download_provider=biorxiv,
)
_PMC_JATS_SPEC = _NativeMarkupSpec(
    name="pmc_jats",
    provider=pmc,
    getter="get_jats",
    identifier="10.1371/journal.pone.0000001",
    canonical="10.1371/journal.pone.0000001",
    namespace="manual",
    markup=_JATS,
    mode="jats",
    expected_title="Introduction",
    transient_hint="Europe PMC",
)
_ALL_MARKUP = pytest.mark.parametrize(
    "spec", [_ARXIV_HTML_SPEC, _BIORXIV_JATS_SPEC, _PMC_JATS_SPEC], ids=lambda s: s.name
)
_DOWNLOAD_MARKUP = pytest.mark.parametrize(
    "spec", [_ARXIV_HTML_SPEC, _BIORXIV_JATS_SPEC], ids=lambda s: s.name
)


class TestConvertPaperNativeMarkup:
    """Shared contract for arXiv HTML, bioRxiv JATS, and Europe PMC JATS fast paths."""

    @_ALL_MARKUP
    @pytest.mark.asyncio
    async def test_converts_from_native_markup_without_pdf(
        self, isolated_cache, monkeypatch, spec: _NativeMarkupSpec
    ):
        calls = stub_async(monkeypatch, spec.provider, spec.getter, {"markup": spec.markup})
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the PDF converter must not run")

        result = await pipeline.convert_paper(spec.identifier)

        assert result["conversion_mode"] == spec.mode
        assert [s["title"] for s in result["sections"]] == [spec.expected_title]
        assert result["total_approx_tokens"] == sum(s["approx_tokens"] for s in result["sections"])
        assert "markdown_path" not in result
        assert [args[0] for args, _ in calls] == [spec.identifier]
        assert (await pipeline.get_paper_sections(spec.canonical))["conversion_mode"] == spec.mode

    @_ALL_MARKUP
    @pytest.mark.asyncio
    async def test_transient_markup_failure_without_pdf_is_retryable(
        self, isolated_cache, monkeypatch, spec: _NativeMarkupSpec
    ):
        stub_async(
            monkeypatch, spec.provider, spec.getter, {"error": "HTTP 503", "retryable": True}
        )
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the PDF converter must not run")

        result = await pipeline.convert_paper(spec.identifier)

        assert result["retryable"] is True
        assert result["conversion_mode"] == spec.mode
        assert spec.transient_hint in result["suggestion"]

    @_ALL_MARKUP
    @pytest.mark.asyncio
    async def test_not_found_without_pdf_points_at_download(
        self, isolated_cache, monkeypatch, spec: _NativeMarkupSpec
    ):
        stub_async(
            monkeypatch, spec.provider, spec.getter, {"error": "No markup", "not_found": True}
        )
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the PDF converter must not run")

        result = await pipeline.convert_paper(spec.identifier)

        assert "download_pdf" in result["suggestion"]
        assert "retryable" not in result

    @_DOWNLOAD_MARKUP
    @pytest.mark.asyncio
    async def test_not_found_falls_through_to_cached_pdf(
        self, isolated_cache, monkeypatch, spec: _NativeMarkupSpec
    ):
        stub_async(
            monkeypatch, spec.provider, spec.getter, {"error": "No markup", "not_found": True}
        )
        _seed_pdf(spec.namespace, spec.canonical)
        seen = stub_async(
            monkeypatch,
            papers,
            "convert_pdf",
            {
                "sections": [],
                "sections_detected": False,
                "cached": False,
                "conversion_mode": "full",
            },
        )

        result = await pipeline.convert_paper(spec.canonical, mode="fast")

        assert result["conversion_mode"] == "full"
        assert seen[0][0][1:] == (spec.namespace, spec.canonical)
        assert seen[0][1] == {"force_refresh": False, "mode": "fast"}

    @_DOWNLOAD_MARKUP
    @pytest.mark.asyncio
    async def test_native_markdown_survives_download_but_not_forced_download(
        self, isolated_cache, monkeypatch, spec: _NativeMarkupSpec
    ):
        stub_async(monkeypatch, spec.provider, spec.getter, {"markup": spec.markup})
        await pipeline.convert_paper(spec.canonical)
        target = routing.resolve_target(spec.canonical)
        stub_async(
            monkeypatch,
            spec.download_provider,
            "download_pdf",
            {"path": str(target["pdf_path"]), "size_bytes": 9, "cached": False},
        )

        kept = await pipeline.download_pdf(spec.canonical)
        assert "cascaded_invalidated" not in kept
        assert stems.markdown_path(spec.namespace, target["canonical"]).exists()

        dropped = await pipeline.download_pdf(spec.canonical, force_refresh=True)
        assert dropped["cascaded_invalidated"] == ["markdown", "sections"]
        assert not stems.markdown_path(spec.namespace, target["canonical"]).exists()

    @pytest.mark.parametrize(
        "failure",
        [
            {"error": "No HTML rendering", "not_found": True},
            {"error": "arXiv server error (HTTP 503).", "retryable": True},
        ],
    )
    @pytest.mark.asyncio
    async def test_force_refresh_with_no_rendering_and_no_pdf_keeps_imported_markdown(
        self, isolated_cache, monkeypatch, failure
    ):
        """Regression: a failed forced refresh deleted the markdown."""
        _seed_index("arxiv", "2301.00001", "## A\n\nb\n", "imported")
        stub_async(monkeypatch, arxiv, "get_html", failure)
        stub_async_fail(monkeypatch, papers, "convert_pdf", "the PDF converter must not run")

        await pipeline.convert_paper("2301.00001", force_refresh=True)

        sections = await pipeline.get_paper_sections("2301.00001")
        assert sections["conversion_mode"] == "imported"
        assert [s["title"] for s in sections["sections"]] == ["A"]

    @pytest.mark.asyncio
    async def test_papers_without_native_markup_never_ask_for_html(
        self, isolated_cache, monkeypatch
    ):
        calls = stub_async(monkeypatch, arxiv, "get_html", {"markup": _RENDERING})

        await pipeline.convert_paper("my-local-paper")

        assert calls == []

    @pytest.mark.asyncio
    async def test_skips_pmc_when_usable_pdf_is_already_cached(self, monkeypatch):
        doi = "10.1371/journal.pone.0000002"
        _seed_pdf("manual", doi)
        stub_async_fail(monkeypatch, pmc, "get_jats", "PMC must not be queried with cached PDF")
        stub_async(
            monkeypatch,
            papers,
            "convert_pdf",
            {
                "sections": [{"index": 0, "title": "Intro", "h3s": [], "approx_tokens": 12}],
                "sections_detected": True,
                "cached": False,
                "conversion_mode": "full",
            },
        )

        result = await pipeline.convert_paper(doi)
        assert result["conversion_mode"] == "full"
        assert result["total_approx_tokens"] == 12


class TestPipelineProgressNotifications:
    @pytest.mark.asyncio
    async def test_download_and_convert_emit_progress_heartbeats(self, tmp_path, monkeypatch):
        events: list[tuple[float, float | None, str | None]] = []

        class FakeCtx:
            async def report_progress(
                self, progress: float, total: float | None = None, message: str | None = None
            ) -> None:
                events.append((progress, total, message))

        monkeypatch.setattr(pipeline, "_PROGRESS_HEARTBEAT_SECONDS", 0.01)

        async def slow_download(identifier, *, force_refresh=False):
            await asyncio.sleep(0.03)
            return {"path": str(tmp_path / "p.pdf"), "size_bytes": 100, "cached": False}

        monkeypatch.setattr(arxiv, "download_pdf", slow_download)

        dl_res = await pipeline.download_pdf("2301.00001", ctx=FakeCtx())
        assert dl_res["size_bytes"] == 100
        assert len(events) >= 3
        assert events[0][0] == 0.0
        assert events[-1][:2] == (1.0, 1.0)

        events.clear()
        _seed_pdf("manual", "my-paper")

        async def slow_convert(pdf, ns, canonical, *, force_refresh=False, mode="full"):
            await asyncio.sleep(0.03)
            return {
                "sections": [{"index": 0, "title": "Intro", "h3s": [], "approx_tokens": 10}],
                "sections_detected": True,
                "cached": False,
                "conversion_mode": mode,
            }

        monkeypatch.setattr(papers, "convert_pdf", slow_convert)

        conv_res = await pipeline.convert_paper("my-paper", ctx=FakeCtx())
        assert conv_res["total_approx_tokens"] == 10
        assert len(events) >= 3
        assert events[0][0] == 0.0
        assert events[-1][:2] == (1.0, 1.0)

    @pytest.mark.asyncio
    async def test_progress_transport_error_does_not_abort_tool(self, monkeypatch):
        class BrokenCtx:
            async def report_progress(self, *args, **kwargs) -> None:
                raise RuntimeError("client disconnected progress channel")

        stub_async(
            monkeypatch,
            arxiv,
            "download_pdf",
            {"path": "/tmp/x.pdf", "size_bytes": 42, "cached": True},
        )

        res = await pipeline.download_pdf("2301.00001", ctx=BrokenCtx())
        assert res["size_bytes"] == 42

    @pytest.mark.asyncio
    async def test_ctx_parameter_is_hidden_from_mcp_schema(self):
        tools = {t.name: t for t in await server.mcp.list_tools()}
        assert "ctx" not in tools["download_pdf"].parameters["properties"]
        assert "ctx" not in tools["convert_paper"].parameters["properties"]


class TestListCachedPapersAndResource:
    @pytest.mark.asyncio
    async def test_lists_pdfs_and_converted_markdown_with_filtering_and_paging(self, tmp_path):
        _seed_pdf("arxiv", "2301.00001", b"%PDF-1.4\n" + b"x" * 100)
        papers.store_markdown_and_index(
            "manual",
            "10.1000/sub/part_1",
            stems.markdown_path("manual", "10.1000/sub/part_1"),
            "# Intro\n\nSome content here.\n",
            "imported",
        )

        full = await pipeline.list_cached_papers()
        assert full["total_papers"] == 2
        assert full["converted_count"] == 1
        assert full["pdf_only_count"] == 1
        assert full["total_disk_bytes"] > 100
        assert full["has_more"] is False
        by_id = {p["canonical_id"]: p for p in full["papers"]}
        assert by_id["2301.00001"]["has_pdf"] is True
        assert by_id["2301.00001"]["has_markdown"] is False
        assert by_id["10.1000/sub/part_1"]["has_markdown"] is True
        assert by_id["10.1000/sub/part_1"]["conversion_mode"] == "imported"
        assert by_id["10.1000/sub/part_1"]["total_approx_tokens"] > 0

        converted_only = await pipeline.list_cached_papers(converted_only=True)
        assert converted_only["total_papers"] == 1
        assert converted_only["papers"][0]["canonical_id"] == "10.1000/sub/part_1"

        ns_filtered = await pipeline.list_cached_papers(namespace="arxiv")
        assert ns_filtered["total_papers"] == 1
        assert ns_filtered["papers"][0]["canonical_id"] == "2301.00001"

        paged = await pipeline.list_cached_papers(page=1, page_size=1)
        assert len(paged["papers"]) == 1
        assert paged["has_more"] is True

    @pytest.mark.asyncio
    async def test_cached_papers_mcp_resource_is_registered(self):
        resources = await server.mcp.list_resources()
        uris = {str(r.uri) for r in resources}
        assert "papers://cached" in uris


# ---------------------------------------------------------------------------
# Cascade: re-downloading a PDF should drop cached markdown + sections
# ---------------------------------------------------------------------------


class TestDownloadPdfCascade:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cached", "force_refresh", "conversion_mode", "expect_cascade"),
        [
            pytest.param(False, True, "full", True, id="force-refresh-fresh"),
            pytest.param(True, True, "full", False, id="cache-hit"),
            pytest.param(False, False, "full", True, id="implicit-fresh"),
            pytest.param(False, False, "imported", False, id="imported-survives-implicit"),
            pytest.param(False, True, "imported", True, id="imported-dropped-by-force"),
        ],
    )
    async def test_cascade_truth_table(
        self, monkeypatch, cached, force_refresh, conversion_mode, expect_cascade
    ):
        """Fresh PDF bytes invalidate converted markdown; cache hits and implicit
        refetches over operator-imported markdown preserve existing artifacts."""
        stub_async(
            monkeypatch,
            arxiv,
            "download_pdf",
            {"path": "/tmp/dummy.pdf", "size_bytes": 1234, "cached": cached},
        )
        canonical = "2301.00001"
        md_path = _seed_index("arxiv", canonical, "# Existing\n\nbody\n", conversion_mode)

        result = await pipeline._download_pdf_by_provider(canonical, force_refresh=force_refresh)

        assert "error" not in result
        assert result.get("cached") is cached
        if expect_cascade:
            assert result.get("cascaded_invalidated") == ["markdown", "sections"]
            assert not md_path.exists()
            assert cache.get("arxiv", "sections", stems.sections_key(canonical)) is None
        else:
            assert "cascaded_invalidated" not in result
            assert md_path.read_text() == "# Existing\n\nbody\n"

    @pytest.mark.asyncio
    async def test_acl_doi_routes_to_the_anthology_and_cascades(self, monkeypatch):
        """The ACL branch of the provider dispatch cascades under ``target['canonical']``."""
        calls = stub_async(
            monkeypatch,
            acl,
            "download_pdf",
            {"path": "/tmp/dummy.pdf", "size_bytes": 1234, "cached": False},
        )
        doi = "10.18653/v1/P16-1160"
        canonical = acl.canonical_key(doi)
        md_path = _seed_index(acl.NAMESPACE, canonical, "# Stale\n", "full")

        result = await pipeline._download_pdf_by_provider(doi, force_refresh=True)

        assert calls == [((doi,), {"force_refresh": True})]
        assert result.get("cascaded_invalidated") == ["markdown", "sections"]
        assert not md_path.exists()
        assert cache.get(acl.NAMESPACE, "sections", stems.sections_key(canonical)) is None

    @pytest.mark.asyncio
    async def test_a_hosted_doi_downloads_as_its_anthology_id_and_brings_its_import(
        self, monkeypatch
    ):
        """A hosted DOI is traded before routing, and its import follows it."""
        doi = "10.1162/tacl.a.63"
        stub_async(
            monkeypatch,
            acl,
            "anthology_id_for_doi",
            lambda candidate: "2026.tacl-1.1" if candidate == doi else None,
        )
        calls = stub_async(monkeypatch, acl, "download_pdf", {"size_bytes": 1234, "cached": True})
        imported = _seed_markdown("manual", doi, "# Imported\n")

        result = await pipeline._download_pdf_by_provider(doi)

        assert "error" not in result
        assert calls[0][0] == ("2026.tacl-1.1",)
        assert stems.markdown_path(acl.NAMESPACE, "2026.tacl-1.1").read_text() == "# Imported\n"
        assert not imported.exists()


class TestSectionNavigationAndDetection:
    """End-to-end chaining from corpus search hits to ``get_paper_section`` and
    headingless/legacy-index detection in ``get_paper_sections``."""

    _DUP_TITLES = (
        "# Paper\n\n"
        "## Results\n\nalpha finding about transformers\n\n"
        "## Methods\n\nmiddle content\n\n"
        "## Results\n\nbeta finding about transformers\n"
    )

    @pytest.mark.asyncio
    async def test_corpus_hit_chains_by_index_when_section_title_is_ambiguous(self):
        _seed_markdown("manual", "dup", self._DUP_TITLES)

        result = await search.search_cached_papers("transformers")
        hit = next(h for h in result["results"] if h["canonical_id"] == "dup")

        by_index = await pipeline.get_paper_section("dup", str(hit["section_index"]))
        by_title = await pipeline.get_paper_section("dup", hit["section"])
        assert "error" not in by_index
        assert by_index["title"] == "Results"
        assert "Ambiguous section title" in by_title["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("canonical", "body", "expected_detected"),
        [
            ("flat", "plain layout text with no markdown headings at all\n" * 50, False),
            ("one", "## Only Section\n\nreal body text\n", True),
            ("dup", _DUP_TITLES, True),
        ],
    )
    async def test_headingless_and_legacy_indices_report_detection_honestly(
        self, canonical, body, expected_detected
    ):
        _seed_markdown("manual", canonical, body)

        result = await pipeline.get_paper_sections(canonical)
        assert result["sections_detected"] is expected_detected
        assert ("sections_note" in result) is (not expected_detected)

        # Legacy cached index missing ``sections_detected`` is recomputed, never guessed.
        key = stems.sections_key(canonical)
        payload = cache.get("manual", "sections", key)
        payload.pop("sections_detected", None)
        cache.put("manual", "sections", key, payload)

        recomputed = await pipeline.get_paper_sections(canonical)
        assert recomputed["sections_detected"] is expected_detected
        assert ("sections_note" in recomputed) is (not expected_detected)
        assert cache.get("manual", "sections", key)["sections_detected"] is expected_detected


class TestConvertPaperPreferPdf:
    @pytest.mark.asyncio
    async def test_prefer_pdf_skips_arxiv_html_and_converts_pdf(self, monkeypatch):
        target = routing.resolve_target("2301.00001")
        target["pdf_path"].parent.mkdir(parents=True, exist_ok=True)
        target["pdf_path"].write_bytes(b"%PDF-1.4\n%%EOF\n")

        async def _fail_html(*args, **kwargs):
            raise AssertionError("HTML path must not be called when prefer_pdf=True")

        monkeypatch.setattr(arxiv, "get_html", _fail_html)
        monkeypatch.setattr(papers, "recorded_conversion_mode", lambda _ns, _cid: "html")

        captured: dict = {}

        async def _fake_convert_pdf(pdf, ns, cid, *, force_refresh=False, mode="full"):
            captured["force_refresh"] = force_refresh
            captured["mode"] = mode
            return {
                "sections": [{"index": 0, "title": "Intro", "approx_tokens": 10}],
                "total_approx_tokens": 10,
                "sections_detected": True,
                "cached": False,
                "conversion_mode": mode,
            }

        monkeypatch.setattr(papers, "convert_pdf", _fake_convert_pdf)

        result = await pipeline.convert_paper("2301.00001", prefer_pdf=True)
        assert result["conversion_mode"] == "full"
        assert captured["force_refresh"] is True
