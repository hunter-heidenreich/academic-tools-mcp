import asyncio
import errno
import os
import shutil
import time
from pathlib import Path

import pytest

from academic_tools_mcp import imports, papers, routing
from academic_tools_mcp.net import stats
from academic_tools_mcp.store import atomic, cache, stems
from academic_tools_mcp.tools import pipeline
from tests.helpers.checksums import markdown_checksum
from tests.helpers.conversion_fakes import c_ctype_locale as _c_ctype_locale, seed_index


@pytest.fixture
def sample_md(tmp_path: Path) -> Path:
    md = tmp_path / "paper.md"
    md.write_text("## Introduction\n\nSome text.\n\n## Methods\n\nMore text.", encoding="utf-8")
    return md


# ---------------------------------------------------------------------------
# Local import
# ---------------------------------------------------------------------------


class TestImportLocalPdf:
    @pytest.mark.parametrize(
        ("fn", "path"),
        [
            (imports.import_local_pdf, "/nonexistent/path.pdf"),
            (imports.import_markdown, "/nonexistent/paper.md"),
        ],
        ids=["pdf", "markdown"],
    )
    def test_file_not_found(self, fn, path):
        result = fn(path, "test-id")
        assert "error" in result
        assert "not found" in result["error"].lower()

    @pytest.mark.parametrize(
        "fn",
        [imports.import_local_pdf, imports.import_markdown],
        ids=["pdf", "markdown"],
    )
    def test_directory_not_file(self, tmp_path, fn):
        result = fn(str(tmp_path), "test-id")
        assert "error" in result
        assert "not a file" in result["error"].lower()

    def test_successful_import(self, real_pdf):
        ident = "10.1038/test-import"
        result = imports.import_local_pdf(str(real_pdf), ident)
        assert "error" not in result
        assert result["identifier"] == ident
        assert result["namespace"] == "manual"
        assert result["size_bytes"] > 0
        assert result["cached"] is False

    def test_copy_failure_is_an_error_dict_and_is_counted(self, real_pdf, monkeypatch):
        """A full disk during the copy owes the same contract as a failed
        ``cache.put``: an error dict rather than a raised OSError, and a
        ``cache_write_failures`` tick so the operator can see the disk."""

        def _full_disk(source, dest):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(atomic, "copy", _full_disk)

        result = imports.import_local_pdf(str(real_pdf), "10.1038/test-nospace")

        assert "error" in result
        assert "Could not copy" in result["error"]
        counters = stats.snapshot()["providers"]["manual"]
        assert counters["cache_write_failures"] == 1, counters

    def test_cached_on_second_import(self, real_pdf):
        ident = "10.1038/test-cached"
        imports.import_local_pdf(str(real_pdf), ident)
        result = imports.import_local_pdf(str(real_pdf), ident)
        assert result["cached"] is True

    def test_tilde_expansion(self):
        result = imports.import_local_pdf("~/nonexistent-paper-12345.pdf", "test")
        assert "error" in result

    @pytest.mark.parametrize(
        ("ident", "expected_ns"),
        [
            ("2301.12345", "arxiv"),
            ("10.1101/2024.01.01.123456", "biorxiv"),
        ],
        ids=["arxiv", "biorxiv"],
    )
    def test_routes_to_provider_namespace(self, real_pdf, ident, expected_ns):
        result = imports.import_local_pdf(str(real_pdf), ident)
        assert "error" not in result
        assert result["namespace"] == expected_ns
        assert expected_ns in result["path"]

    @pytest.mark.parametrize(
        "payload",
        [b"\xff\xd8\xff\xe0 some jpeg bytes", b""],
        ids=["non-pdf-magic", "empty"],
    )
    def test_rejects_invalid_pdf_bytes(self, tmp_path, payload):
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(payload)
        result = imports.import_local_pdf(str(bad), "10.1038/test-invalid")
        assert "error" in result
        assert "%PDF-" in result["error"]


# ---------------------------------------------------------------------------
# Markdown import
# ---------------------------------------------------------------------------


class TestImportMarkdown:
    def test_successful_import(self, sample_md):
        ident = "10.1038/test-md"
        result = imports.import_markdown(str(sample_md), ident)
        assert "error" not in result
        assert result["identifier"] == ident
        assert result["namespace"] == "manual"
        assert result["cached"] is False
        assert len(result["sections"]) == 2
        assert result["sections"][0]["title"] == "Introduction"
        assert result["sections"][1]["title"] == "Methods"

    def test_cached_on_second_import(self, sample_md):
        ident = "10.1038/test-md-cached"
        imports.import_markdown(str(sample_md), ident)
        result = imports.import_markdown(str(sample_md), ident)
        assert result["cached"] is True

    def test_sections_available_immediately(self, sample_md):
        """After import, section cache should be populated in the right namespace."""
        ident = "10.1038/test-md-sections"
        result = imports.import_markdown(str(sample_md), ident)

        canonical = routing.resolve_target(ident)["canonical"]
        cached = cache.get(result["namespace"], "sections", stems.sections_key(canonical))
        assert cached is not None
        assert len(cached["sections"]) == 2

    def test_cached_sections_carry_markdown_checksum(self, sample_md):
        """import_markdown must store a markdown_checksum like convert_pdf,
        so a later convert_paper trusts the cache instead of re-parsing."""
        ident = "10.1038/test-md-checksum"
        result = imports.import_markdown(str(sample_md), ident)

        namespace = result["namespace"]
        canonical = routing.resolve_target(ident)["canonical"]
        cached = cache.get(namespace, "sections", stems.sections_key(canonical))
        assert cached is not None
        md_path = stems.markdown_path(namespace, canonical)
        assert cached["markdown_checksum"] == markdown_checksum(md_path)

    def test_cached_sections_carry_every_key_a_conversion_writes(self, sample_md):
        """An imported entry must be indistinguishable in shape from a converted
        one. It carried only sections + markdown_checksum, and because
        ``reparse_sections_locked`` accepts an entry whose checksum matches,
        the missing ``sections_detected`` was never recomputed."""
        ident = "10.1038/test-md-keys"
        result = imports.import_markdown(str(sample_md), ident)

        canonical = routing.resolve_target(ident)["canonical"]
        cached = cache.get(result["namespace"], "sections", stems.sections_key(canonical))
        assert set(cached) == {
            "sections",
            "sections_detected",
            "markdown_checksum",
            "conversion_mode",
            "canonical_id",
        }
        assert cached["canonical_id"] == canonical
        # "imported" rather than None: this markdown never ran through a
        # converter, which is a different fact from "converted before the field
        # existed".
        assert cached["conversion_mode"] == "imported"
        assert cached["sections_detected"] is True

    @pytest.mark.asyncio
    async def test_headingless_import_is_reported_as_undetected(self, tmp_path):
        """The bug this shape fix exists for. A hand-made plain-text conversion
        has no headings, so ``get_paper_sections`` must say so instead of
        reporting one synthetic Preamble as a real section."""
        md = tmp_path / "paper.md"
        md.write_text("Plain text conversion with no headings.\nSecond line.\n", encoding="utf-8")

        ident = "headingless-test"
        assert "error" not in imports.import_markdown(str(md), ident)

        result = await pipeline.get_paper_sections(ident)

        assert result["sections_detected"] is False
        assert "sections_note" in result

    def test_imported_markdown_is_stored_verbatim(self, tmp_path):
        """Image links survive import. The converter path rewrites them because
        its paths point into an extraction dir that is deleted on return; an
        imported file is the operator's own text and its links may resolve."""
        md = tmp_path / "paper.md"
        body = "## Figures\n\n![A plot](./figures/plot.png)\n\nTrailing spaces   \n"
        md.write_text(body, encoding="utf-8")

        ident = "10.1038/test-md-verbatim"
        result = imports.import_markdown(str(md), ident)

        canonical = routing.resolve_target(ident)["canonical"]
        md_path = stems.markdown_path(result["namespace"], canonical)
        assert md_path.read_text(encoding="utf-8") == body

    def test_arxiv_markdown_routes_to_arxiv_namespace(self, sample_md):
        result = imports.import_markdown(str(sample_md), "2301.12345")
        assert "error" not in result
        assert result["namespace"] == "arxiv"
        assert "arxiv" in result["markdown_path"]

    def test_rejects_non_utf8_markdown(self, tmp_path):
        bad = tmp_path / "paper.md"
        # latin-1 byte that's not valid UTF-8 mid-stream
        bad.write_bytes(b"## Title\n\nCaf\xe9 \xff bytes\n")

        result = imports.import_markdown(str(bad), "10.1038/test-utf8")
        assert "error" in result
        assert "UTF-8" in result["error"]


# ---------------------------------------------------------------------------
# Re-import / force_refresh, atomicity, encoding
# ---------------------------------------------------------------------------


class TestImportForceRefresh:
    def test_force_refresh_replaces_pdf_and_cascades(self, tmp_path):
        v1 = tmp_path / "v1.pdf"
        v1.write_bytes(b"%PDF-1.4 version ONE")
        v2 = tmp_path / "v2.pdf"
        v2.write_bytes(b"%PDF-1.4 version TWO is strictly longer")
        ident = "10.1234/force-refresh-pdf"

        first = imports.import_local_pdf(str(v1), ident)
        assert first["cached"] is False
        # A brand-new import has nothing to cascade.
        assert "cascaded_invalidated" not in first

        namespace = first["namespace"]
        canonical = routing.resolve_target(ident)["canonical"]

        # Simulate a prior conversion: markdown + sections cache present.
        md_path = seed_index(namespace, canonical, "## Stale\n\nOld converted text.", "fast")

        # Without force_refresh, re-import is a cache hit and old bytes survive.
        hit = imports.import_local_pdf(str(v2), ident)
        assert hit["cached"] is True
        assert routing.resolve_target(ident)["pdf_path"].read_bytes() == b"%PDF-1.4 version ONE"

        # With force_refresh, new bytes land and derived state is dropped.
        refreshed = imports.import_local_pdf(str(v2), ident, force_refresh=True)
        assert refreshed["cached"] is False
        assert refreshed["cascaded_invalidated"] == ["markdown", "sections"]
        assert (
            routing.resolve_target(ident)["pdf_path"].read_bytes()
            == b"%PDF-1.4 version TWO is strictly longer"
        )
        assert not md_path.exists()
        assert cache.get(namespace, "sections", stems.sections_key(canonical)) is None

    def test_force_refresh_replaces_markdown(self, tmp_path):
        md1 = tmp_path / "v1.md"
        md1.write_text("## Alpha\n\nFirst.", encoding="utf-8")
        md2 = tmp_path / "v2.md"
        md2.write_text("## Beta\n\nSecond.\n\n## Gamma\n\nThird.", encoding="utf-8")
        ident = "10.1234/force-refresh-md"

        first = imports.import_markdown(str(md1), ident)
        assert first["cached"] is False
        assert [s["title"] for s in first["sections"]] == ["Alpha"]

        # Cache hit keeps v1.
        hit = imports.import_markdown(str(md2), ident)
        assert hit["cached"] is True
        assert [s["title"] for s in hit["sections"]] == ["Alpha"]

        refreshed = imports.import_markdown(str(md2), ident, force_refresh=True)
        assert refreshed["cached"] is False
        assert [s["title"] for s in refreshed["sections"]] == ["Beta", "Gamma"]

        namespace = refreshed["namespace"]
        canonical = routing.resolve_target(ident)["canonical"]
        md_path = stems.markdown_path(namespace, canonical)
        assert md_path.read_text(encoding="utf-8") == "## Beta\n\nSecond.\n\n## Gamma\n\nThird."
        cached = cache.get(namespace, "sections", stems.sections_key(canonical))
        assert [s["title"] for s in cached["sections"]] == ["Beta", "Gamma"]
        assert cached["markdown_checksum"] == markdown_checksum(md_path)


class TestImportAtomicityAndEncoding:
    def test_zero_byte_cached_pdf_is_not_served(self, real_pdf):
        ident = "10.1234/zero-byte"

        dest = routing.resolve_target(ident)["pdf_path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"")  # truncated/torn leftover from an interrupted import

        result = imports.import_local_pdf(str(real_pdf), ident)
        assert result["cached"] is False
        assert dest.read_bytes() == real_pdf.read_bytes()

    def test_cache_hit_survives_an_unlink_between_the_check_and_the_stat(
        self, real_pdf, monkeypatch
    ):
        """The cached-hit branch goes through ``streaming.cached_hit``,
        not a local check-then-stat, so a PDF unlinked in that window is a
        miss we re-import rather than an OSError out of the tool."""
        ident = "10.1234/unlink-race"

        dest = routing.resolve_target(ident)["pdf_path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 already here")

        real_stat = Path.stat
        seen = {"n": 0}

        def vanishing_stat(self, *args, **kwargs):
            # Fail cached_hit's stat after exists() passes.
            if self == dest:
                seen["n"] += 1
                # Stats on dest, in order: exists(), then cached_hit's single
                # stat. Fail the second so cached_hit returns None and the copy
                # re-creates the file, letting later stats succeed.
                if seen["n"] == 2:
                    raise OSError("file vanished")
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", vanishing_stat)

        result = imports.import_local_pdf(str(real_pdf), ident)

        assert "error" not in result
        assert result["cached"] is False
        assert dest.read_bytes() == real_pdf.read_bytes()

    def test_a_failed_size_read_after_the_copy_is_an_error_not_an_oserror(
        self, real_pdf, monkeypatch
    ):
        """The size read is inside the copy's ``try``: it is part of landing
        the file, so a vanished destination surfaces on the ``{error}``
        contract rather than raising out of the tool."""
        ident = "10.1234/post-copy-race"
        dest = routing.resolve_target(ident)["pdf_path"]

        real_stat = Path.stat

        def vanishing_stat(self, *args, **kwargs):
            if self == dest:
                # ENOENT so Path.exists() reads it as "absent" rather than
                # re-raising, the way a real concurrent unlink behaves.
                raise OSError(errno.ENOENT, "file vanished")
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", vanishing_stat)

        result = imports.import_local_pdf(str(real_pdf), ident)

        assert "error" in result
        assert "file vanished" in result["error"]

    def test_import_local_pdf_atomic_copy_no_torn_file(self, real_pdf, monkeypatch):
        ident = "10.1234/atomic-copy"
        dest = routing.resolve_target(ident)["pdf_path"]

        def boom(*_a, **_kw):
            raise OSError("copy interrupted")

        monkeypatch.setattr(shutil, "copyfileobj", boom)

        result = imports.import_local_pdf(str(real_pdf), ident)
        assert "error" in result
        assert not dest.exists(), "a failed copy left a torn canonical PDF"
        assert list(dest.parent.glob("*.tmp")) == []

    def test_markdown_import_survives_non_utf8_locale(self, tmp_path):
        md = tmp_path / "p.md"
        content = "## Café\n\nMüller, François-René — 数据 \U0001f600\n"
        md.write_text(content, encoding="utf-8")
        ident = "10.1234/non-ascii"

        with _c_ctype_locale():
            first = imports.import_markdown(str(md), ident)
            assert "error" not in first
            assert first["cached"] is False
            # Cached-branch re-read must also decode UTF-8 under the C locale.
            second = imports.import_markdown(str(md), ident)
            assert "error" not in second
            assert second["cached"] is True

        namespace = first["namespace"]
        canonical = routing.resolve_target(ident)["canonical"]
        md_path = stems.markdown_path(namespace, canonical)
        assert md_path.read_text(encoding="utf-8") == content


class TestImportPaperToolDoesNotBlockTheLoop:
    """The import helpers copy up to MAX_PDF_BYTES and parse whole documents.
    Run inline they stall every concurrent tool call for the duration, so the
    tool boundary hands them to a worker thread — the same treatment
    get_paper_section and find_in_paper already give their reads."""

    @pytest.mark.asyncio
    async def test_a_slow_import_does_not_stall_a_concurrent_call(self, real_pdf, monkeypatch):
        real_import = imports.import_local_pdf

        def slow_import(*args, **kwargs):
            time.sleep(0.20)  # blocking, as a large atomic copy is
            return real_import(*args, **kwargs)

        monkeypatch.setattr(imports, "import_local_pdf", slow_import)

        stop = False
        worst_gap = 0.0

        async def heartbeat() -> None:
            # Measure the longest interval the loop went unserviced. Counting
            # ticks over a window is not enough: a blocking call finishes
            # before the window is even sampled, so the count comes out fine.
            nonlocal worst_gap
            last = time.monotonic()
            while not stop:
                await asyncio.sleep(0.005)
                now = time.monotonic()
                worst_gap = max(worst_gap, now - last)
                last = now

        beat = asyncio.create_task(heartbeat())
        await asyncio.sleep(0.02)  # let it establish a baseline cadence
        assert "error" not in await pipeline.import_paper(str(real_pdf), "10.1234/slow-import")
        stop = True
        await beat

        # Run inline, the 0.20s blocking copy owns the loop for its whole
        # duration and the gap is ~0.20s. Off-loop it stays near the 5ms tick.
        assert worst_gap < 0.15, f"event loop stalled for {worst_gap:.3f}s during import"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filename", "payload", "ident"),
        [
            ("paper.md", b"## Intro\n\nBody.\n", "10.1234/locked-import"),
            ("paper.pdf", b"%PDF-1.4 body", "10.1234/locked-pdf-import"),
        ],
    )
    async def test_import_holds_the_sections_lock(self, tmp_path, filename, payload, ident):
        src = tmp_path / filename
        src.write_bytes(payload)
        target = routing.resolve_target(ident)

        lock = papers.sections_lock(target["namespace"], target["canonical"])
        await lock.acquire()
        task = asyncio.create_task(pipeline.import_paper(str(src), ident))
        try:
            await asyncio.sleep(0.05)
            assert not task.done(), "import_paper proceeded without the sections lock"
        finally:
            lock.release()
        assert "error" not in await task


class TestImportPaperTool:
    @pytest.mark.asyncio
    async def test_force_refresh_replaces_and_cascades(self, tmp_path):
        v1 = tmp_path / "v1.pdf"
        v1.write_bytes(b"%PDF-1.4 ONE")
        v2 = tmp_path / "v2.pdf"
        v2.write_bytes(b"%PDF-1.4 TWO is longer")
        ident = "10.1234/tool-force-refresh"

        first = await pipeline.import_paper(str(v1), ident)
        assert first["cached"] is False
        # Tool boundary strips on-disk paths.
        assert "path" not in first

        refreshed = await pipeline.import_paper(str(v2), ident, force_refresh=True)
        assert refreshed["cached"] is False
        assert refreshed["cascaded_invalidated"] == ["markdown", "sections"]
        assert routing.resolve_target(ident)["pdf_path"].read_bytes() == b"%PDF-1.4 TWO is longer"

    @pytest.mark.asyncio
    async def test_markdown_force_refresh_slims_to_section_count(self, tmp_path):
        md1 = tmp_path / "v1.md"
        md1.write_text("## A\n\nx.", encoding="utf-8")
        md2 = tmp_path / "v2.md"
        md2.write_text("## A\n\nx.\n\n## B\n\ny.", encoding="utf-8")
        ident = "10.1234/tool-md-refresh"

        await pipeline.import_paper(str(md1), ident)
        result = await pipeline.import_paper(str(md2), ident, force_refresh=True)
        assert result["cached"] is False
        assert result["section_count"] == 2
        assert "sections" not in result
        assert "markdown_path" not in result


# ---------------------------------------------------------------------------
# Argument checks and the read-failure branches
# ---------------------------------------------------------------------------


class TestBlankIdentifier:
    """A blank identifier keys the empty string, so every blank import collides.

    ``safe_stem("")`` is ``""``: the paper cached as ``.pdf`` / ``.md`` and the
    next blank import was served the first one as ``cached: True``.
    """

    @pytest.mark.parametrize("identifier", ["", "   ", "doi:", "DOI: "])
    @pytest.mark.parametrize(
        ("filename", "payload", "fn"),
        [
            ("paper.pdf", b"%PDF-1.4 fake content", imports.import_local_pdf),
            ("paper.md", b"## Intro\n\nHello.", imports.import_markdown),
        ],
    )
    def test_blank_identifier_is_rejected(self, tmp_path, identifier, filename, payload, fn):
        src = tmp_path / filename
        src.write_bytes(payload)

        result = fn(str(src), identifier)

        assert "Blank identifier" in result["error"]

    def test_nothing_is_written_to_the_cache(self, real_pdf):
        imports.import_local_pdf(str(real_pdf), "  ")
        assert not (cache.CACHE_ROOT / "manual" / "pdfs").exists()


class TestSourceAndCacheReadFailures:
    """Every read in the import path returns ``{error}``, never a raw OSError."""

    @pytest.mark.parametrize(
        ("fn", "fixture_name", "method_name"),
        [
            (imports.import_local_pdf, "real_pdf", "open"),
            (imports.import_markdown, "sample_md", "read_text"),
        ],
        ids=["pdf", "markdown"],
    )
    def test_an_unreadable_source_is_an_error(
        self, request, monkeypatch, fn, fixture_name, method_name
    ):
        src = request.getfixturevalue(fixture_name)
        resolved = src.resolve()
        real_method = getattr(Path, method_name)

        def refusing(self, *args, **kwargs):
            if self == resolved:
                raise OSError(errno.EACCES, "Permission denied")
            return real_method(self, *args, **kwargs)

        monkeypatch.setattr(Path, method_name, refusing)

        result = fn(str(src), "10.1038/unreadable")

        assert "Could not read file" in result["error"]

    def test_corrupt_cached_markdown_is_reported_as_corrupt(self, sample_md):
        """The cached re-read is explicit UTF-8, so non-UTF-8 bytes are an error."""
        ident = "10.1038/corrupt-cache"
        assert "error" not in imports.import_markdown(str(sample_md), ident)

        target = routing.resolve_target(ident)
        stems.markdown_path(target["namespace"], target["canonical"]).write_bytes(b"\xff\xfe# T")

        result = imports.import_markdown(str(sample_md), ident)

        assert "not valid UTF-8" in result["error"]
        assert "force_refresh=True" in result["error"]

    def test_an_unreadable_cached_markdown_is_an_error(self, sample_md, monkeypatch):
        ident = "10.1038/unreadable-cache"
        assert "error" not in imports.import_markdown(str(sample_md), ident)

        target = routing.resolve_target(ident)
        cached_path = stems.markdown_path(target["namespace"], target["canonical"])
        real_read_text = Path.read_text

        def refusing_read_text(self, *args, **kwargs):
            if self == cached_path:
                raise OSError(errno.EIO, "I/O error")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", refusing_read_text)

        result = imports.import_markdown(str(sample_md), ident)

        assert "Could not read cached markdown" in result["error"]


class TestResponseIdentifierIsTheCacheKey:
    """The echoed identifier is the key the file is filed under, not the input."""

    @pytest.mark.parametrize(
        ("fn", "fixture_name", "raw_id", "expected_id", "expected_ns"),
        [
            (imports.import_local_pdf, "real_pdf", "arXiv:2301.00001v2", "2301.00001v2", "arxiv"),
            (
                imports.import_markdown,
                "sample_md",
                "https://doi.org/10.1038/S41586-024-00002-2",
                "10.1038/s41586-024-00002-2",
                "manual",
            ),
        ],
        ids=["arxiv-prefix", "doi-url"],
    )
    def test_echoed_identifier_is_canonical(
        self, request, fn, fixture_name, raw_id, expected_id, expected_ns
    ):
        src = request.getfixturevalue(fixture_name)
        result = fn(str(src), raw_id)
        assert result["identifier"] == expected_id
        assert result["namespace"] == expected_ns

    def test_the_echo_is_what_a_later_call_routes_on(self, real_pdf):
        first = imports.import_local_pdf(str(real_pdf), "arXiv:2301.00002")
        again = imports.import_local_pdf(str(real_pdf), first["identifier"])

        assert again["cached"] is True
        assert again["identifier"] == first["identifier"]


class TestImportAllowedDirs:
    @pytest.fixture
    def allowlist_dirs(self, tmp_path, monkeypatch):
        allowed = tmp_path / "allowed"
        outside = tmp_path / "outside"
        allowed.mkdir()
        outside.mkdir()
        monkeypatch.setenv("IMPORT_ALLOWED_DIRS", str(allowed))
        return allowed, outside

    def test_blocks_pdf_and_markdown_outside_allowlist(self, allowlist_dirs):
        _, outside = allowlist_dirs
        pdf = outside / "secret.pdf"
        pdf.write_bytes(b"%PDF-1.4\nbody")
        md = outside / "secret.md"
        md.write_text("# Secret\n", encoding="utf-8")

        pdf_res = imports.import_local_pdf(str(pdf), "secret-pdf")
        md_res = imports.import_markdown(str(md), "secret-md")

        assert "outside IMPORT_ALLOWED_DIRS" in pdf_res["error"]
        assert "outside IMPORT_ALLOWED_DIRS" in md_res["error"]

    def test_refuses_nonexistent_outside_path_without_leaking_existence(
        self, tmp_path, allowlist_dirs
    ):
        res = imports.import_local_pdf(str(tmp_path / "nope.pdf"), "nope")
        assert "outside IMPORT_ALLOWED_DIRS" in res["error"]

    def test_blocks_symlink_escaping_allowed_dir(self, allowlist_dirs):
        allowed, outside = allowlist_dirs
        target = outside / "secret.md"
        target.write_text("# Secret\n", encoding="utf-8")
        link = allowed / "escape.md"
        link.symlink_to(target)

        res = imports.import_markdown(str(link), "escape")
        assert "outside IMPORT_ALLOWED_DIRS" in res["error"]

    def test_allows_files_inside_multiple_pathsep_dirs(self, tmp_path, monkeypatch):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        pdf = dir_a / "ok.pdf"
        pdf.write_bytes(b"%PDF-1.4\nbody")
        md = dir_b / "ok.md"
        md.write_text("# Title\n\nBody\n", encoding="utf-8")

        monkeypatch.setenv("IMPORT_ALLOWED_DIRS", f"{dir_a}{os.pathsep}{dir_b}")

        pdf_res = imports.import_local_pdf(str(pdf), "ok-pdf")
        md_res = imports.import_markdown(str(md), "ok-md")

        assert "error" not in pdf_res
        assert "error" not in md_res
