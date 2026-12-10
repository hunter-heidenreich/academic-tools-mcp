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
from pathlib import Path

import pytest

from academic_tools_mcp import imports, papers, routing, server
from academic_tools_mcp.providers import acl, arxiv, biorxiv, openalex, pmc
from academic_tools_mcp.store import cache, stems
from academic_tools_mcp.tools import pipeline
from tests.helpers.conversion_fakes import (
    c_ctype_locale as _c_ctype_locale,
    seed_index as _seed_index,
    seed_markdown as _seed_markdown,
)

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
            result = await server.get_paper_sections(ident)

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

        task = asyncio.create_task(server.get_paper_sections(ident))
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

        result = await server.get_paper_section(ident, "A")
        assert "error" in result
        assert "not converted" in result["error"].lower()

        md_result = await server.get_paper_markdown(ident)
        assert "error" in md_result
        assert "not converted" in md_result["error"].lower()


# ---------------------------------------------------------------------------
# #4 — convert_paper must strip internal paths from error responses too
# ---------------------------------------------------------------------------


class TestConvertErrorStripsPaths:
    @pytest.mark.asyncio
    async def test_convert_paper_strips_paths_on_error(self, isolated_cache, monkeypatch):
        ident = "strip-error"
        target = routing.resolve_target(ident)
        # The pdf.exists() precheck must pass so we reach papers.convert_pdf.
        pdf = target["pdf_path"]
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(b"%PDF-1.4 stub")

        async def _convert_with_path(*args, **kwargs):
            return {
                "error": "boom",
                "retryable": False,
                "markdown_path": "/secret/cache/x.md",
                "path": "/secret/cache/x.pdf",
            }

        monkeypatch.setattr(papers, "convert_pdf", _convert_with_path)

        result = await server.convert_paper(ident)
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

        result = await server.import_paper(str(source), "full-disk")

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
        _serve_html(monkeypatch, {"markup": _RENDERING})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper("arXiv:2301.00001")

        assert result["retryable"] is True
        assert result["conversion_mode"] == "html"
        assert result["suggestion"], "every convert_paper error owes a suggestion"
        assert "markdown_path" not in result


# ---------------------------------------------------------------------------
# download_pdf — the tool, not the private dispatcher
# ---------------------------------------------------------------------------


def _fake_download(**payload):
    """A provider ``download_pdf`` returning ``payload``, recording its args."""
    seen = {}

    async def _download(identifier, *, force_refresh=False):
        seen["identifier"] = identifier
        seen["force_refresh"] = force_refresh
        return dict(payload)

    return _download, seen


class TestDownloadPdfTool:
    @pytest.mark.asyncio
    async def test_success_reports_size_and_cached_but_never_the_path(
        self, isolated_cache, monkeypatch
    ):
        """The documented success shape, with the cache path filtered out.

        `path` is what `_strip_internal_paths` exists to drop; nothing else
        drove the tool, so a regression that removed the wrapper here would
        have leaked the cache layout to the agent with the suite still green.
        """
        download, _ = _fake_download(path="/cache/arxiv/pdfs/x.pdf", size_bytes=99, cached=False)
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        result = await server.download_pdf("2301.00001")

        assert result["size_bytes"] == 99
        assert result["cached"] is False
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_acl_extra_fields_survive_the_strip(self, isolated_cache, monkeypatch):
        """`anthology_id` / `pdf_url` are upstream facts, not cache paths."""
        download, _ = _fake_download(
            path="/cache/acl_anthology/pdfs/x.pdf",
            size_bytes=5,
            cached=True,
            anthology_id="P16-1160",
            pdf_url="https://aclanthology.org/P16-1160.pdf",
        )
        monkeypatch.setattr(acl, "download_pdf", download)

        result = await server.download_pdf("10.18653/v1/P16-1160")

        assert result["anthology_id"] == "P16-1160"
        assert result["pdf_url"].startswith("https://")
        assert "path" not in result

    @pytest.mark.asyncio
    async def test_the_flags_reach_the_provider(self, isolated_cache, monkeypatch):
        download, seen = _fake_download(path="/x.pdf", size_bytes=1, cached=True)
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        await server.download_pdf("arXiv:2301.00001", force_refresh=True)

        assert seen == {"identifier": "arXiv:2301.00001", "force_refresh": True}

    @pytest.mark.asyncio
    async def test_a_definitive_failure_points_at_import_paper(self, isolated_cache, monkeypatch):
        """A withdrawn paper is not a dead end — there is still import_paper.

        Provider errors carry a retry verdict but no recovery advice; agents
        branch on `suggestion`, so this was the one error shape in the module
        that reached them without one.
        """
        download, _ = _fake_download(
            error="No PDF link found for arXiv ID: 2301.00001", retryable=False
        )
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        result = await server.download_pdf("2301.00001")

        assert "import_paper" in result["suggestion"]
        assert result["retryable"] is False

    @pytest.mark.asyncio
    async def test_a_transient_failure_says_retry_instead(self, isolated_cache, monkeypatch):
        download, _ = _fake_download(error="arXiv server error (HTTP 503).", retryable=True)
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        result = await server.download_pdf("2301.00001")

        assert "retry" in result["suggestion"].lower()
        assert "import_paper" not in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_providers_own_suggestion_is_not_overwritten(self, isolated_cache, monkeypatch):
        """`enrich_error` fills a gap; it never argues with the provider."""
        download, _ = _fake_download(
            error="Open-access PDF not found", retryable=False, suggestion="Ask the publisher."
        )
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        result = await server.download_pdf("2301.00001")

        assert result["suggestion"] == "Ask the publisher."

    @pytest.mark.asyncio
    async def test_a_generic_doi_is_refused_with_both_escape_hatches(self, isolated_cache):
        result = await server.download_pdf("10.1234/generic")

        assert "Cannot auto-download" in result["error"]
        assert "allow_oa_url=True" in result["suggestion"]
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_an_error_result_never_cascades(self, isolated_cache, monkeypatch):
        """The arm of the cascade guard that protects against data loss.

        A failed refresh leaves the previous PDF in place, so its markdown is
        still the right description of it.
        """
        download, _ = _fake_download(error="boom", retryable=True, cached=False)
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        md_path = _seed_markdown("arxiv", "2301.00001", "# Keep me\n")

        result = await server.download_pdf("2301.00001", force_refresh=True)

        assert "cascaded_invalidated" not in result
        assert md_path.read_text() == "# Keep me\n"

    @pytest.mark.asyncio
    async def test_a_result_without_a_cached_flag_never_cascades(self, isolated_cache, monkeypatch):
        """`is False`, not falsiness: an absent flag is not a claim of freshness."""
        download, _ = _fake_download(path="/x.pdf", size_bytes=1)
        monkeypatch.setattr(server.arxiv, "download_pdf", download)

        md_path = _seed_markdown("arxiv", "2301.00001", "# Keep me\n")

        result = await server.download_pdf("2301.00001", force_refresh=True)

        assert "cascaded_invalidated" not in result
        assert md_path.exists()


# ---------------------------------------------------------------------------
# convert_paper — the failure advice, chosen per cause
# ---------------------------------------------------------------------------


def _seed_pdf(identifier, body=b"%PDF-1.4 stub"):
    target = routing.resolve_target(identifier)
    pdf = target["pdf_path"]
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(body)
    return pdf


def _fake_convert(**payload):
    seen = {}

    async def _convert(pdf_path, namespace, canonical, *, force_refresh=False, mode="full"):
        seen.update(force_refresh=force_refresh, mode=mode, canonical=canonical)
        return dict(payload)

    return _convert, seen


class TestConvertPaperTool:
    @pytest.mark.asyncio
    async def test_success_shape_without_the_markdown_path(self, isolated_cache, monkeypatch):
        _seed_pdf("conv-ok")
        convert, seen = _fake_convert(
            markdown_path="/cache/manual/markdown/conv-ok.md",
            sections=[{"index": 0, "title": "A", "h3s": [], "approx_tokens": 4}],
            sections_detected=True,
            cached=False,
            conversion_mode="full",
        )
        monkeypatch.setattr(papers, "convert_pdf", convert)

        result = await server.convert_paper("conv-ok", force_refresh=True, mode="fast")

        assert result["conversion_mode"] == "full"
        assert result["sections_detected"] is True
        assert result["total_approx_tokens"] == 4
        assert result["cached"] is False
        assert "markdown_path" not in result
        assert seen["force_refresh"] is True
        assert seen["mode"] == "fast"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body", [None, b"", b"<html>not a pdf</html>"], ids=["absent", "empty", "not-a-pdf"]
    )
    async def test_an_unusable_pdf_is_a_miss_not_a_conversion(
        self, isolated_cache, monkeypatch, body
    ):
        """`is_usable_pdf`, not `exists()`: a 0-byte or HTML leftover is a miss.

        Handing either to the converter spends the global lock on a file that
        cannot convert, and reports the failure against the paper.
        """
        if body is not None:
            _seed_pdf("conv-bad", body)

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("the converter must not be reached")

        monkeypatch.setattr(papers, "convert_pdf", boom)

        result = await server.convert_paper("conv-bad")

        assert "PDF not cached" in result["error"]
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_busy_offers_the_lock_free_mode(self, isolated_cache, monkeypatch):
        _seed_pdf("conv-busy")
        convert, _ = _fake_convert(
            error="Another conversion is in progress.",
            retryable=True,
            busy=True,
            conversion_mode="full",
            in_progress={"namespace": "manual", "canonical": "other"},
        )
        monkeypatch.setattr(papers, "convert_pdf", convert)

        result = await server.convert_paper("conv-busy")

        assert "mode='fast'" in result["suggestion"]
        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_a_full_timeout_offers_fast(self, isolated_cache, monkeypatch):
        _seed_pdf("conv-slow")
        convert, _ = _fake_convert(
            error="PDF conversion timed out after 1800s. Increase PDF_CONVERT_TIMEOUT",
            retryable=False,
            timed_out=True,
            timeout_seconds=1800,
            conversion_mode="full",
        )
        monkeypatch.setattr(papers, "convert_pdf", convert)

        result = await server.convert_paper("conv-slow", mode="full")

        assert "mode='fast'" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_fast_timeout_offers_full_and_never_blames_the_pdf(
        self, isolated_cache, monkeypatch
    ):
        """The suggestion must not contradict the error it rides beside.

        `convert.py` says "increase PDF_FAST_CONVERT_TIMEOUT"; a catch-all that
        answers "the PDF is corrupted, do not retry" sends the agent to abandon
        a paper that `mode='full'` converts.
        """
        _seed_pdf("conv-fast-slow")
        convert, _ = _fake_convert(
            error="Fast PDF extraction timed out after 120s. Increase PDF_FAST_CONVERT_TIMEOUT",
            retryable=False,
            timed_out=True,
            timeout_seconds=120,
            conversion_mode="fast",
        )
        monkeypatch.setattr(papers, "convert_pdf", convert)

        result = await server.convert_paper("conv-fast-slow", mode="fast")

        assert "mode='full'" in result["suggestion"]
        assert "PDF_FAST_CONVERT_TIMEOUT" in result["suggestion"]
        assert "corrupt" not in result["suggestion"].lower()

    @pytest.mark.asyncio
    async def test_a_missing_converter_is_not_reported_as_a_bad_pdf(
        self, isolated_cache, monkeypatch
    ):
        """An operator fix, not a paper defect — so no cause is asserted."""
        _seed_pdf("conv-nospawn")
        convert, _ = _fake_convert(
            error="Could not start fast PDF extractor subprocess: [Errno 2] pdftotext",
            retryable=False,
            conversion_mode="fast",
            pdf_size_mb=1.2,
        )
        monkeypatch.setattr(papers, "convert_pdf", convert)

        result = await server.convert_paper("conv-nospawn", mode="fast")

        assert "Read the error above" in result["suggestion"]
        assert "import_paper" in result["suggestion"]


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

        result = await server.get_paper_sections(ident)

        assert result["conversion_mode"] == mode

    @pytest.mark.asyncio
    async def test_total_approx_tokens_sums_the_sections(self, isolated_cache):
        ident = "totals"
        target = routing.resolve_target(ident)
        _seed_index(
            target["namespace"], target["canonical"], "## A\n\nalpha\n\n## B\n\nbeta\n", "full"
        )

        result = await server.get_paper_sections(ident)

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

        stale = await server.get_paper_sections(ident)
        assert stale["sections"][0]["title"] == "A"

        fresh = await server.get_paper_sections(ident, force_refresh=True)
        assert fresh["sections"][0]["title"] == "B"
        assert fresh["conversion_mode"] == "full"


class TestGetPaperSectionTool:
    @pytest.mark.asyncio
    async def test_an_unconverted_paper_gets_the_pipeline_chain(self, isolated_cache):
        result = await server.get_paper_section("never-converted", "0")

        assert "not converted" in result["error"].lower()
        assert "convert_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_paging_threads_offset_and_max_chars(self, isolated_cache):
        ident = "pager"
        target = routing.resolve_target(ident)
        body = "x" * 100
        _seed_markdown(target["namespace"], target["canonical"], f"## A\n\n{body}\n")

        first = await server.get_paper_section(ident, "A", max_chars=40)
        assert first["chars_returned"] == 40
        assert first["total_chars"] == 100
        assert first["has_more"] is True

        rest = await server.get_paper_section(
            ident, "A", offset=first["next_offset"], max_chars=100
        )
        assert first["content"] + rest["content"] == body
        assert rest["has_more"] is False
        assert rest["next_offset"] is None

    @pytest.mark.asyncio
    async def test_an_out_of_range_index_names_the_range(self, isolated_cache):
        ident = "oor"
        target = routing.resolve_target(ident)
        _seed_markdown(target["namespace"], target["canonical"], "## A\n\nbody\n")

        result = await server.get_paper_section(ident, "7")

        assert "out of range" in result["error"]

    @pytest.mark.asyncio
    async def test_an_ambiguous_title_lists_the_matches(self, isolated_cache):
        ident = "ambig"
        target = routing.resolve_target(ident)
        _seed_markdown(
            target["namespace"], target["canonical"], "## Results\n\na\n\n## Results\n\nb\n"
        )

        result = await server.get_paper_section(ident, "Results")

        assert "Ambiguous" in result["error"]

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

        result = await server.get_paper_section(ident, "Results")

        assert result["title"] == "Results"
        assert result["content"] == "a"


class TestGetPaperMarkdownTool:
    @pytest.mark.asyncio
    async def test_an_unconverted_paper_gets_the_pipeline_chain(self, isolated_cache):
        result = await server.get_paper_markdown("never-converted")

        assert "not converted" in result["error"].lower()
        assert "convert_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_reads_full_markdown_and_pages_by_offset(self, isolated_cache):
        ident = "full-md"
        target = routing.resolve_target(ident)
        markdown = "## Intro\n\nAlpha body.\n\n## Methods\n\nBeta body.\n"
        _seed_markdown(target["namespace"], target["canonical"], markdown)

        full = await server.get_paper_markdown(ident)
        assert full["content"] == markdown.strip()
        assert full["has_more"] is False
        assert full["next_offset"] is None

        first = await server.get_paper_markdown(ident, max_chars=15)
        assert first["chars_returned"] == 15
        assert first["has_more"] is True
        rest = await server.get_paper_markdown(ident, offset=first["next_offset"], max_chars=1000)
        assert first["content"] + rest["content"] == markdown.strip()
        assert rest["has_more"] is False
        assert rest["next_offset"] is None

    @pytest.mark.asyncio
    async def test_offset_beyond_document_length_returns_error(self, isolated_cache):
        ident = "md-oor"
        target = routing.resolve_target(ident)
        _seed_markdown(target["namespace"], target["canonical"], "## A\n\nbody\n")

        result = await server.get_paper_markdown(ident, offset=999)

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

        result = await server.import_paper(str(source), "ext-check")

        assert "Unsupported file extension" in result["error"]
        assert ".md/.markdown" in result["suggestion"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("suffix", [".md", ".markdown", ".MD", ".Markdown"])
    async def test_markdown_routes_on_the_lowercased_suffix(self, isolated_cache, tmp_path, suffix):
        source = tmp_path / f"paper{suffix}"
        source.write_text("## A\n\nbody\n\n## B\n\nmore\n", encoding="utf-8")

        result = await server.import_paper(str(source), f"md{suffix}")

        assert result["section_count"] == 2
        assert "sections" not in result
        assert "markdown_path" not in result

    @pytest.mark.asyncio
    async def test_an_uppercase_pdf_still_routes_to_the_pdf_branch(self, isolated_cache, tmp_path):
        source = tmp_path / "paper.PDF"
        source.write_bytes(b"%PDF-1.4 stub")

        result = await server.import_paper(str(source), "upper-pdf")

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

        first = await server.import_paper(str(source), "md-cached")
        second = await server.import_paper(str(source), "md-cached")

        assert first["cached"] is False
        assert second["cached"] is True
        assert second["section_count"] == first["section_count"] == 1
        assert "sections" not in second

    @pytest.mark.asyncio
    async def test_an_import_error_passes_through_unslimmed(self, isolated_cache, tmp_path):
        result = await server.import_paper(str(tmp_path / "missing.md"), "gone")

        assert "error" in result
        assert "section_count" not in result

    @pytest.mark.asyncio
    async def test_the_echoed_identifier_is_the_cache_key(self, isolated_cache, tmp_path):
        source = tmp_path / "paper.md"
        source.write_text("## A\n\nbody\n", encoding="utf-8")

        result = await server.import_paper(str(source), "arXiv:2301.00001v2")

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
        async def fake_resolve_pmid(pmid, **kwargs):
            return {"doi": self.DOI, "openalex_id": "https://openalex.org/W1"}

        monkeypatch.setattr(openalex, "resolve_pmid", fake_resolve_pmid)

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
        result = await server.import_paper(str(self._markdown(tmp_path)), spelling)

        assert result["identifier"] == self.DOI
        assert result["namespace"] == "manual"

    @pytest.mark.asyncio
    async def test_a_pmid_import_reads_back_under_either_spelling(self, isolated_cache, tmp_path):
        """Writer and readers agree on one key, so the chain does not dead-end."""
        await server.import_paper(str(self._markdown(tmp_path)), "pmid:20079334")

        sections = await server.get_paper_sections("20079334")
        assert sections["total_sections"] == 1
        assert sections["conversion_mode"] == "imported"

        md = await server.get_paper_markdown("20079334")
        assert md["content"] == "# Intro\n\nthe body"

        hits = await server.find_in_paper("pmid:20079334", "the body")
        assert hits["paper_identifier"] == self.DOI
        assert hits["result_count"] == 1

    @pytest.mark.asyncio
    async def test_an_import_orphaned_under_a_pmid_stem_is_repaired_on_resolve(
        self, isolated_cache
    ):
        """The lazy migration: an older build's PMID-keyed import becomes readable.

        Its ``conversion_mode`` rides along, so the repair does not expose an
        operator's own markdown to ``download_pdf``'s cascade.
        """
        _seed_markdown("manual", "pmid:20079334", "# Intro\n\nstranded\n")
        cache.put(
            "manual",
            "sections",
            stems.sections_key("pmid:20079334"),
            {
                "sections": [],
                "sections_detected": True,
                "markdown_checksum": stems.checksum_text("# Intro\n\nstranded\n"),
                "conversion_mode": "imported",
            },
        )

        sections = await server.get_paper_sections("pmid:20079334")

        assert sections["conversion_mode"] == "imported"
        assert stems.markdown_path("manual", self.DOI).exists()

    @pytest.mark.asyncio
    async def test_a_failed_pmid_lookup_writes_nothing(self, isolated_cache, tmp_path, monkeypatch):
        """An unresolvable PMID is an error, never a fallback to a manual label."""

        async def unresolvable(pmid, **kwargs):
            return {"error": f"No work found for PMID: {pmid}", "not_found": True}

        monkeypatch.setattr(openalex, "resolve_pmid", unresolvable)

        result = await server.import_paper(str(self._markdown(tmp_path)), "pmid:20079334")

        assert result["not_found"] is True
        assert not stems.markdown_path("manual", "pmid:20079334").exists()


# ---------------------------------------------------------------------------
# convert_paper: arXiv's HTML rendering first
# ---------------------------------------------------------------------------

_RENDERING = (
    '<article class="ltx_document"><section>'
    '<h2 class="ltx_title ltx_title_section">1 Intro</h2><p>Body.</p></section></article>'
)


def _serve_html(monkeypatch, result):
    calls = []

    async def fake_get_html(arxiv_id, *, force_refresh=False):
        calls.append((arxiv_id, force_refresh))
        return result

    monkeypatch.setattr(arxiv, "get_html", fake_get_html)
    return calls


def _no_pdf_conversion(monkeypatch):
    async def fail(*args, **kwargs):
        raise AssertionError("the PDF converter must not run")

    monkeypatch.setattr(papers, "convert_pdf", fail)


class TestConvertPaperHtmlFirst:
    @pytest.mark.asyncio
    async def test_an_arxiv_paper_converts_from_html_with_no_pdf(self, isolated_cache, monkeypatch):
        calls = _serve_html(monkeypatch, {"markup": _RENDERING})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper("arXiv:2301.00001")

        assert result["conversion_mode"] == "html"
        assert [s["title"] for s in result["sections"]] == ["1 Intro"]
        assert result["total_approx_tokens"] == sum(s["approx_tokens"] for s in result["sections"])
        assert "markdown_path" not in result
        assert calls == [("arXiv:2301.00001", False)]
        sections = await server.get_paper_sections("2301.00001")
        assert sections["conversion_mode"] == "html"

    @pytest.mark.asyncio
    async def test_no_rendering_falls_through_to_the_pdf(self, isolated_cache, monkeypatch):
        _serve_html(monkeypatch, {"error": "No HTML rendering", "not_found": True})
        target = routing.resolve_target("2301.00001")
        target["pdf_path"].parent.mkdir(parents=True, exist_ok=True)
        target["pdf_path"].write_bytes(b"%PDF-1.4 stub")
        seen = []

        async def fake_convert(pdf, ns, canonical, **kwargs):
            seen.append((ns, canonical, kwargs))
            return {
                "sections": [],
                "sections_detected": False,
                "cached": False,
                "conversion_mode": "full",
            }

        monkeypatch.setattr(papers, "convert_pdf", fake_convert)

        result = await server.convert_paper("2301.00001", mode="fast")

        assert result["conversion_mode"] == "full"
        assert seen == [("arxiv", "2301.00001", {"force_refresh": False, "mode": "fast"})]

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
        md_path = stems.markdown_path("arxiv", "2301.00001")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        papers.store_markdown_and_index("arxiv", "2301.00001", md_path, "## A\n\nb\n", "imported")
        _serve_html(monkeypatch, failure)
        _no_pdf_conversion(monkeypatch)

        await server.convert_paper("2301.00001", force_refresh=True)

        sections = await server.get_paper_sections("2301.00001")
        assert sections["conversion_mode"] == "imported"
        assert [s["title"] for s in sections["sections"]] == ["A"]

    @pytest.mark.asyncio
    async def test_no_rendering_and_no_pdf_points_at_download(self, isolated_cache, monkeypatch):
        _serve_html(monkeypatch, {"error": "No HTML rendering", "not_found": True})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper("2301.00001")

        assert "download_pdf" in result["suggestion"]
        assert "retryable" not in result

    @pytest.mark.asyncio
    async def test_a_transient_html_failure_without_a_pdf_is_retryable(
        self, isolated_cache, monkeypatch
    ):
        _serve_html(monkeypatch, {"error": "arXiv server error (HTTP 503).", "retryable": True})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper("2301.00001")

        assert result["retryable"] is True
        assert result["conversion_mode"] == "html"
        assert "download_pdf" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_papers_without_native_markup_never_ask_for_html(
        self, isolated_cache, monkeypatch
    ):
        calls = _serve_html(monkeypatch, {"markup": _RENDERING})

        await server.convert_paper("my-local-paper")

        assert calls == []

    @pytest.mark.asyncio
    async def test_html_markdown_survives_a_download_but_not_a_forced_one(
        self, isolated_cache, monkeypatch
    ):
        _serve_html(monkeypatch, {"markup": _RENDERING})
        await server.convert_paper("2301.00001")
        target = routing.resolve_target("2301.00001")

        async def fresh_download(identifier, *, force_refresh=False):
            return {"path": str(target["pdf_path"]), "size_bytes": 9, "cached": False}

        monkeypatch.setattr(arxiv, "download_pdf", fresh_download)

        kept = await server.download_pdf("2301.00001")
        assert "cascaded_invalidated" not in kept
        assert stems.markdown_path("arxiv", "2301.00001").exists()

        dropped = await server.download_pdf("2301.00001", force_refresh=True)
        assert dropped["cascaded_invalidated"] == ["markdown", "sections"]
        assert not stems.markdown_path("arxiv", "2301.00001").exists()


_JATS = (
    "<article><front><article-meta><title-group><article-title>T</article-title>"
    "</title-group></article-meta></front><body><sec><title>Introduction</title>"
    "<p>Body.</p></sec></body></article>"
)
_BIORXIV_DOI = "10.1101/2024.01.01.573838"


def _serve_jats(monkeypatch, result):
    calls = []

    async def fake_get_jats(doi, *, force_refresh=False):
        calls.append((doi, force_refresh))
        return result

    monkeypatch.setattr(biorxiv, "get_jats", fake_get_jats)
    return calls


class TestConvertPaperJatsFirst:
    @pytest.mark.asyncio
    async def test_a_biorxiv_paper_converts_from_jats_with_no_pdf(
        self, isolated_cache, monkeypatch
    ):
        calls = _serve_jats(monkeypatch, {"markup": _JATS})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper(f"doi:{_BIORXIV_DOI}")

        assert result["conversion_mode"] == "jats"
        assert [s["title"] for s in result["sections"]] == ["Introduction"]
        assert "markdown_path" not in result
        assert calls == [(f"doi:{_BIORXIV_DOI}", False)]

    @pytest.mark.asyncio
    async def test_a_transient_jats_failure_without_a_pdf_names_biorxiv(
        self, isolated_cache, monkeypatch
    ):
        _serve_jats(monkeypatch, {"error": "bioRxiv HTTP 503", "retryable": True})
        _no_pdf_conversion(monkeypatch)

        result = await server.convert_paper(_BIORXIV_DOI)

        assert result["retryable"] is True
        assert result["conversion_mode"] == "jats"
        assert result["suggestion"].startswith(
            "bioRxiv's JATS full text is temporarily unavailable"
        )

    @pytest.mark.asyncio
    async def test_no_jats_falls_through_to_the_pdf(self, isolated_cache, monkeypatch):
        _serve_jats(monkeypatch, {"error": "No JATS full text", "not_found": True})
        target = routing.resolve_target(_BIORXIV_DOI)
        target["pdf_path"].parent.mkdir(parents=True, exist_ok=True)
        target["pdf_path"].write_bytes(b"%PDF-1.4 stub")
        seen = []

        async def fake_convert(pdf, ns, canonical, **kwargs):
            seen.append(ns)
            return {
                "sections": [],
                "sections_detected": False,
                "cached": False,
                "conversion_mode": "full",
            }

        monkeypatch.setattr(papers, "convert_pdf", fake_convert)

        result = await server.convert_paper(_BIORXIV_DOI)

        assert result["conversion_mode"] == "full"
        assert seen == ["biorxiv"]

    @pytest.mark.asyncio
    async def test_jats_markdown_survives_a_download_but_not_a_forced_one(
        self, isolated_cache, monkeypatch
    ):
        _serve_jats(monkeypatch, {"markup": _JATS})
        await server.convert_paper(_BIORXIV_DOI)
        target = routing.resolve_target(_BIORXIV_DOI)

        async def fresh_download(identifier, *, force_refresh=False):
            return {"path": str(target["pdf_path"]), "size_bytes": 9, "cached": False}

        monkeypatch.setattr(biorxiv, "download_pdf", fresh_download)

        kept = await server.download_pdf(_BIORXIV_DOI)
        assert "cascaded_invalidated" not in kept
        assert stems.markdown_path("biorxiv", target["canonical"]).exists()

        dropped = await server.download_pdf(_BIORXIV_DOI, force_refresh=True)
        assert dropped["cascaded_invalidated"] == ["markdown", "sections"]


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

        dl_res = await server.download_pdf("2301.00001", ctx=FakeCtx())
        assert dl_res["size_bytes"] == 100
        assert len(events) >= 3
        assert events[0][0] == 0.0
        assert events[-1][:2] == (1.0, 1.0)

        events.clear()
        pdf_path = tmp_path / "manual" / "pdfs" / "my-paper.pdf"
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\ncontent")

        async def slow_convert(pdf, ns, canonical, *, force_refresh=False, mode="full"):
            await asyncio.sleep(0.03)
            return {
                "sections": [{"index": 0, "title": "Intro", "h3s": [], "approx_tokens": 10}],
                "sections_detected": True,
                "cached": False,
                "conversion_mode": mode,
            }

        monkeypatch.setattr(papers, "convert_pdf", slow_convert)

        conv_res = await server.convert_paper("my-paper", ctx=FakeCtx())
        assert conv_res["total_approx_tokens"] == 10
        assert len(events) >= 3
        assert events[0][0] == 0.0
        assert events[-1][:2] == (1.0, 1.0)

    @pytest.mark.asyncio
    async def test_progress_transport_error_does_not_abort_tool(self, monkeypatch):
        class BrokenCtx:
            async def report_progress(self, *args, **kwargs) -> None:
                raise RuntimeError("client disconnected progress channel")

        async def fake_download(identifier, *, force_refresh=False):
            return {"path": "/tmp/x.pdf", "size_bytes": 42, "cached": True}

        monkeypatch.setattr(arxiv, "download_pdf", fake_download)

        res = await server.download_pdf("2301.00001", ctx=BrokenCtx())
        assert res["size_bytes"] == 42

    @pytest.mark.asyncio
    async def test_ctx_parameter_is_hidden_from_mcp_schema(self):
        tools = {t.name: t for t in await server.mcp.list_tools()}
        assert "ctx" not in tools["download_pdf"].parameters["properties"]
        assert "ctx" not in tools["convert_paper"].parameters["properties"]


class TestListCachedPapersAndResource:
    @pytest.mark.asyncio
    async def test_lists_pdfs_and_converted_markdown_with_filtering_and_paging(self, tmp_path):
        pdf_path = stems.pdf_path("arxiv", "2301.00001")
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\n" + b"x" * 100)

        md_path = stems.markdown_path("manual", "10.1000/sub/part_1")
        papers.store_markdown_and_index(
            "manual",
            "10.1000/sub/part_1",
            md_path,
            "# Intro\n\nSome content here.\n",
            "imported",
        )

        full = await server.list_cached_papers()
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

        converted_only = await server.list_cached_papers(converted_only=True)
        assert converted_only["total_papers"] == 1
        assert converted_only["papers"][0]["canonical_id"] == "10.1000/sub/part_1"

        ns_filtered = await server.list_cached_papers(namespace="arxiv")
        assert ns_filtered["total_papers"] == 1
        assert ns_filtered["papers"][0]["canonical_id"] == "2301.00001"

        paged = await server.list_cached_papers(page=1, page_size=1)
        assert len(paged["papers"]) == 1
        assert paged["has_more"] is True

    @pytest.mark.asyncio
    async def test_cached_papers_mcp_resource_is_registered(self):
        resources = await server.mcp.list_resources()
        uris = {str(r.uri) for r in resources}
        assert "papers://cached" in uris


class TestPmcJatsPipeline:
    @pytest.mark.asyncio
    async def test_converts_doi_via_europe_pmc_jats_without_pdf(self, monkeypatch):
        seen: list[str] = []

        async def fake_jats(identifier, *, force_refresh=False):
            seen.append(identifier)
            return {"markup": _JATS}

        monkeypatch.setattr(pmc, "get_jats", fake_jats)

        result = await server.convert_paper("10.1371/journal.pone.0000001")

        assert seen == ["10.1371/journal.pone.0000001"]
        assert result["conversion_mode"] == "jats"
        assert result["sections_detected"] is True
        assert result["total_approx_tokens"] > 0

    @pytest.mark.asyncio
    async def test_skips_pmc_when_usable_pdf_is_already_cached(self, monkeypatch):
        doi = "10.1371/journal.pone.0000002"
        pdf_path = routing.resolve_target(doi)["pdf_path"]
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\nbody")

        async def fail_if_called(*args, **kwargs):
            raise AssertionError("PMC should not be queried when a local PDF is cached")

        async def fake_convert_pdf(pdf, ns, canonical, *, force_refresh=False, mode="full"):
            return {
                "sections": [{"index": 0, "title": "Intro", "h3s": [], "approx_tokens": 12}],
                "sections_detected": True,
                "cached": False,
                "conversion_mode": mode,
            }

        monkeypatch.setattr(pmc, "get_jats", fail_if_called)
        monkeypatch.setattr(papers, "convert_pdf", fake_convert_pdf)

        result = await server.convert_paper(doi)
        assert result["conversion_mode"] == "full"
        assert result["total_approx_tokens"] == 12

    @pytest.mark.asyncio
    async def test_falls_through_to_pdf_not_cached_when_pmc_returns_not_found(self, monkeypatch):
        async def fake_jats(identifier, *, force_refresh=False):
            return {"error": "No PMCID", "not_found": True}

        monkeypatch.setattr(pmc, "get_jats", fake_jats)

        result = await server.convert_paper("10.1038/not-in-pmc")
        assert "PDF not cached" in result["error"]

    @pytest.mark.asyncio
    async def test_transient_pmc_error_surfaces_with_suggestion(self, monkeypatch):
        async def fake_jats(identifier, *, force_refresh=False):
            return {"error": "Europe PMC 503", "retryable": True}

        monkeypatch.setattr(pmc, "get_jats", fake_jats)

        result = await server.convert_paper("10.1371/journal.pone.0000003")
        assert result["retryable"] is True
        assert result["conversion_mode"] == "jats"
        assert "Europe PMC" in result["suggestion"]


# ---------------------------------------------------------------------------
# Cascade: re-downloading a PDF should drop cached markdown + sections
# ---------------------------------------------------------------------------


class TestDownloadPdfCascade:
    @pytest.mark.asyncio
    async def test_force_refresh_drops_markdown_and_sections(self, monkeypatch):
        """force_refresh=True with cached=False in the result invalidates
        the converted markdown and section index for that paper."""

        # Stub arxiv.download_pdf to claim a successful re-download
        async def fake_download(arxiv_id, *, force_refresh=False):
            return {
                "path": "/tmp/dummy.pdf",
                "size_bytes": 1234,
                "cached": False,
            }

        monkeypatch.setattr(server.arxiv, "download_pdf", fake_download)

        # Place a fake markdown + sections cache for the canonical id
        canonical = "2301.00001"
        md_path = stems.markdown_path("arxiv", canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Stale\n\nold markdown content\n")
        cache.put(
            "arxiv",
            "sections",
            stems.sections_key(canonical),
            {"sections": [{"index": 0, "title": "Stale"}], "markdown_checksum": "x"},
        )
        assert md_path.exists()

        result = await pipeline._download_pdf_by_provider("2301.00001", force_refresh=True)

        # The cascade must have happened
        assert "error" not in result
        assert result.get("cached") is False
        assert result.get("cascaded_invalidated") == ["markdown", "sections"]
        assert not md_path.exists(), "Markdown should have been deleted"
        assert cache.get("arxiv", "sections", stems.sections_key(canonical)) is None, (
            "Sections cache should have been invalidated"
        )

    @pytest.mark.asyncio
    async def test_no_cascade_on_cache_hit(self, monkeypatch):
        """When the PDF was served from cache (cached=True), no cascade —
        the existing markdown is still consistent with the bytes on disk."""

        async def fake_download(arxiv_id, *, force_refresh=False):
            return {
                "path": "/tmp/dummy.pdf",
                "size_bytes": 1234,
                "cached": True,
            }

        monkeypatch.setattr(server.arxiv, "download_pdf", fake_download)

        canonical = "2301.00002"
        md_path = stems.markdown_path("arxiv", canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Fresh\n\nstill valid\n")

        result = await pipeline._download_pdf_by_provider("2301.00002", force_refresh=True)
        assert result.get("cached") is True
        assert "cascaded_invalidated" not in result
        assert md_path.exists(), "Cached-hit must NOT delete markdown"

    @pytest.mark.asyncio
    async def test_acl_doi_routes_to_the_anthology_and_cascades(self, monkeypatch):
        """The ACL branch of the provider dispatch, end to end.

        The cascade drops artifacts keyed on ``target["canonical"]``, so this
        also pins that the ACL PDF is filed under that same key.
        """
        seen = {}

        async def fake_download(doi, *, force_refresh=False):
            seen["doi"] = doi
            seen["force_refresh"] = force_refresh
            return {"path": "/tmp/dummy.pdf", "size_bytes": 1234, "cached": False}

        monkeypatch.setattr(acl, "download_pdf", fake_download)

        doi = "10.18653/v1/P16-1160"
        canonical = acl.canonical_key(doi)
        md_path = stems.markdown_path(acl.NAMESPACE, canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Stale\n")
        cache.put(
            acl.NAMESPACE,
            "sections",
            stems.sections_key(canonical),
            {"sections": [], "markdown_checksum": "x"},
        )

        result = await pipeline._download_pdf_by_provider(doi, force_refresh=True)

        assert seen == {"doi": doi, "force_refresh": True}
        assert result.get("cascaded_invalidated") == ["markdown", "sections"]
        assert not md_path.exists()
        assert cache.get(acl.NAMESPACE, "sections", stems.sections_key(canonical)) is None

    @pytest.mark.asyncio
    async def test_a_hosted_doi_downloads_as_its_anthology_id_and_brings_its_import(
        self, monkeypatch
    ):
        """A hosted DOI is traded before routing, and its import follows it."""
        doi = "10.1162/tacl.a.63"
        seen = {}

        async def hosted(candidate):
            return "2026.tacl-1.1" if candidate == doi else None

        async def fake_download(identifier, *, force_refresh=False):
            seen["identifier"] = identifier
            return {"size_bytes": 1234, "cached": True}

        monkeypatch.setattr(acl, "anthology_id_for_doi", hosted)
        monkeypatch.setattr(acl, "download_pdf", fake_download)

        imported = stems.markdown_path("manual", doi)
        imported.parent.mkdir(parents=True, exist_ok=True)
        imported.write_text("# Imported\n")

        result = await pipeline._download_pdf_by_provider(doi)

        assert "error" not in result
        assert seen == {"identifier": "2026.tacl-1.1"}
        assert stems.markdown_path(acl.NAMESPACE, "2026.tacl-1.1").read_text() == "# Imported\n"
        assert not imported.exists()

    @pytest.mark.asyncio
    async def test_fresh_bytes_cascade_without_force_refresh(self, monkeypatch):
        """New bytes on disk invalidate the markdown they superseded.

        The cascade is keyed on what happened, not on what the caller asked
        for: a PDF that was evicted and re-fetched leaves the old markdown
        describing a file that is gone, and ``convert_paper`` would serve it as
        ``cached: True``.
        """

        async def fake_download(arxiv_id, *, force_refresh=False):
            return {"path": "/tmp/dummy.pdf", "size_bytes": 100, "cached": False}

        monkeypatch.setattr(server.arxiv, "download_pdf", fake_download)

        canonical = "2301.00003"
        md_path = stems.markdown_path("arxiv", canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Stale\n")
        cache.put(
            "arxiv",
            "sections",
            stems.sections_key(canonical),
            {"sections": [], "markdown_checksum": "x", "conversion_mode": "full"},
        )

        result = await pipeline._download_pdf_by_provider("2301.00003", force_refresh=False)

        assert result["cascaded_invalidated"] == ["markdown", "sections"]
        assert not md_path.exists()

    @pytest.mark.asyncio
    async def test_imported_markdown_survives_an_implicit_cascade(self, monkeypatch):
        """Markdown the operator supplied is not converter output to redo.

        No converter can reproduce it, so a download that merely refilled an
        absent PDF must not destroy it. Explicit ``force_refresh=True`` still
        does — that is what the flag means.
        """

        async def fake_download(arxiv_id, *, force_refresh=False):
            return {"path": "/tmp/dummy.pdf", "size_bytes": 100, "cached": False}

        monkeypatch.setattr(server.arxiv, "download_pdf", fake_download)

        canonical = "2301.00004"
        md_path = stems.markdown_path("arxiv", canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("# Hand written\n")
        cache.put(
            "arxiv",
            "sections",
            stems.sections_key(canonical),
            {"sections": [], "markdown_checksum": "x", "conversion_mode": "imported"},
        )

        result = await pipeline._download_pdf_by_provider("2301.00004", force_refresh=False)
        assert "cascaded_invalidated" not in result
        assert md_path.read_text() == "# Hand written\n"

        forced = await pipeline._download_pdf_by_provider("2301.00004", force_refresh=True)
        assert forced["cascaded_invalidated"] == ["markdown", "sections"]
        assert not md_path.exists()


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

        result = await server.search_cached_papers("transformers")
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
