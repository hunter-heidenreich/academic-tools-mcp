"""Running a converter: command building, the subprocess, and both modes.

Covers ``papers.convert``. Every subprocess here is faked — the suite asserts
what the driver does with an outcome, never that a real converter works.
"""

import asyncio
import shlex
import signal
from pathlib import Path

import pytest

from academic_tools_mcp import papers
from academic_tools_mcp.papers import convert_pdf, store_markdown_and_index
from academic_tools_mcp.papers.convert import (
    _DEFAULT_FAST_CONVERT_TIMEOUT,
    _DEFAULT_PDF_CONVERT_TIMEOUT,
    _build_converter_command,
    _build_fast_converter_command,
    _busy_error,
    _cached_response,
    _resolve_convert_timeout,
    _resolve_fast_convert_timeout,
)
from academic_tools_mcp.store import cache, stems
from tests.helpers.checksums import markdown_checksum
from tests.helpers.conversion_fakes import (
    env,
    fake_proc,
    seed_markdown,
    spawning,
)


@pytest.fixture
def no_spawn(monkeypatch):
    async def _fail(*args, **kwargs):
        raise AssertionError("this path must not reach the subprocess")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail)


# ---------------------------------------------------------------------------
# convert_pdf cache paths (subprocess path is not exercised here)
# ---------------------------------------------------------------------------


class TestConvertPdfCachePaths:
    """When the markdown is already cached, convert_pdf must never invoke
    the slow subprocess — even if the sections cache is missing or stale.
    """

    @pytest.fixture
    def fail_if_subprocess(self, monkeypatch):
        # Any attempt to spawn a subprocess in this test is a bug
        async def _fail(*args, **kwargs):
            raise AssertionError("convert_pdf should not invoke the subprocess on this path")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail)

    _seed_markdown = staticmethod(seed_markdown)

    @pytest.mark.asyncio
    async def test_serves_cached_markdown_without_the_subprocess(
        self, isolated_cache, fail_if_subprocess
    ):
        ns, canonical = "test", "doc-1"
        md_path = self._seed_markdown(ns, canonical, "## A\n\nx\n\n## B\n\ny\n")
        sections = papers.parse_sections(md_path.read_text())
        cache.put(
            ns,
            "sections",
            stems.sections_key(canonical),
            {
                "sections": sections,
                "markdown_checksum": markdown_checksum(md_path),
            },
        )

        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical)
        assert result["cached"] is True
        assert result["sections"] == sections

    @pytest.mark.asyncio
    async def test_reparses_when_sections_cache_missing(self, isolated_cache, fail_if_subprocess):
        # The bug fix: markdown exists, sections cache missing -> re-parse,
        # do NOT re-run the subprocess (which would also overwrite markdown).
        ns, canonical = "test", "doc-2"
        self._seed_markdown(ns, canonical, "## Intro\n\nhi\n\n## Methods\n\nstuff\n")

        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical)
        assert result["cached"] is True
        titles = [s["title"] for s in result["sections"]]
        assert titles == ["Intro", "Methods"]

        # And the sections cache is now populated for next time
        refreshed = cache.get(ns, "sections", stems.sections_key(canonical))
        assert refreshed is not None
        assert refreshed["sections"] == result["sections"]

    @pytest.mark.asyncio
    async def test_reparses_when_checksum_stale(self, isolated_cache, fail_if_subprocess):
        # Markdown was edited externally so the cached checksum no longer matches.
        ns, canonical = "test", "doc-3"
        self._seed_markdown(ns, canonical, "## Old\n\nold body\n")
        cache.put(
            ns,
            "sections",
            stems.sections_key(canonical),
            {
                "sections": [{"index": 0, "title": "Old", "h3s": [], "approx_tokens": 1}],
                "markdown_checksum": "deadbeef",  # deliberately wrong
            },
        )

        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical)
        assert result["cached"] is True
        # Re-parsed from current markdown, not the stale cache
        assert [s["title"] for s in result["sections"]] == ["Old"]

        refreshed = cache.get(ns, "sections", stems.sections_key(canonical))
        assert refreshed["markdown_checksum"] != "deadbeef"

    @pytest.mark.asyncio
    async def test_reparses_when_checksum_missing(self, isolated_cache, fail_if_subprocess):
        # A sections cache entry written before the checksum field existed
        # (or by any path that didn't persist one) must be treated as stale,
        # not valid — otherwise external edits to the markdown go undetected.
        ns, canonical = "test", "doc-5"
        md_path = self._seed_markdown(ns, canonical, "## Fresh\n\nbody\n")
        cache.put(
            ns,
            "sections",
            stems.sections_key(canonical),
            {
                "sections": [{"index": 0, "title": "Stale", "h3s": [], "approx_tokens": 1}],
                "markdown_checksum": None,
            },
        )

        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical)
        assert [s["title"] for s in result["sections"]] == ["Fresh"]

        refreshed = cache.get(ns, "sections", stems.sections_key(canonical))
        assert refreshed["markdown_checksum"] == markdown_checksum(md_path)

    @pytest.mark.asyncio
    async def test_errors_when_neither_markdown_nor_pdf_exists(self, isolated_cache):
        ns, canonical = "test", "doc-4"
        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical)
        assert "error" in result
        assert "PDF not found" in result["error"]

    @pytest.mark.asyncio
    async def test_force_refresh_drops_markdown_and_sections(self, isolated_cache):
        # force_refresh must blow away the cached markdown AND the
        # sections cache, so the next call falls through to "PDF not
        # found" (no PDF here) — proving both halves were cleared.
        ns, canonical = "test", "doc-force-refresh"
        md_path = self._seed_markdown(ns, canonical, "## A\n\nbody\n")
        cache.put(
            ns,
            "sections",
            stems.sections_key(canonical),
            {
                "sections": [{"index": 0, "title": "A", "h3s": [], "approx_tokens": 1}],
                "markdown_checksum": markdown_checksum(md_path),
            },
        )

        result = await convert_pdf(Path("/nonexistent.pdf"), ns, canonical, force_refresh=True)
        assert "error" in result
        assert not md_path.exists(), "force_refresh should unlink the markdown"
        assert cache.get(ns, "sections", stems.sections_key(canonical)) is None, (
            "force_refresh should invalidate the sections cache"
        )

    @pytest.mark.asyncio
    async def test_concurrent_callers_reparse_only_once(
        self, isolated_cache, fail_if_subprocess, monkeypatch
    ):
        # Two concurrent callers on the same paper with no sections cache
        # must serialise via the per-paper lock: only the first re-parses,
        # the second sees the freshly written cache entry. Without the lock
        # both would re-parse and race to write.
        ns, canonical = "test", "concurrent-1"
        self._seed_markdown(ns, canonical, "## A\n\nx\n\n## B\n\ny\n")

        parse_calls = 0
        real_parse = papers.index.parse_sections_and_detect

        def counting_parse(markdown):
            nonlocal parse_calls
            parse_calls += 1
            return real_parse(markdown)

        monkeypatch.setattr(papers.index, "parse_sections_and_detect", counting_parse)

        results = await asyncio.gather(
            convert_pdf(Path("/nonexistent.pdf"), ns, canonical),
            convert_pdf(Path("/nonexistent.pdf"), ns, canonical),
            convert_pdf(Path("/nonexistent.pdf"), ns, canonical),
        )

        assert all(r.get("cached") is True for r in results)
        titles = [s["title"] for s in results[0]["sections"]]
        assert titles == ["A", "B"]
        assert parse_calls == 1, (
            f"expected exactly one re-parse under the per-paper lock, got {parse_calls}"
        )

    @pytest.mark.asyncio
    async def test_markdown_unlinked_between_exists_and_lock_is_a_miss(
        self, isolated_cache, monkeypatch
    ):
        # TOCTOU regression: convert_pdf checks md_path.exists() *before*
        # acquiring the per-paper lock, then reads inside it. A concurrent
        # unlink (force_refresh, or the download_pdf cascade which doesn't take
        # the lock) in that gap must NOT raise FileNotFoundError — it must be
        # treated as a cache miss and fall through cleanly.
        ns, canonical = "test", "toctou-1"
        md_path = self._seed_markdown(ns, canonical, "## A\n\nbody\n")

        # Hold the paper's lock so the convert_pdf task blocks after its outer
        # exists() check (which sees the file) and before its read.
        lock = papers.sections_lock(ns, canonical)
        await lock.acquire()

        task = asyncio.create_task(convert_pdf(Path("/nonexistent.pdf"), ns, canonical))
        # Let the task run up to the lock acquisition.
        await asyncio.sleep(0)

        # Simulate the unsynchronised cascade delete, then release the lock.
        md_path.unlink()
        lock.release()

        # Pre-fix this raised FileNotFoundError; post-fix it's a clean miss.
        result = await task
        assert "error" in result
        assert "PDF not found" in result["error"]


class TestConvertPdfSubprocessFailures:
    """The subprocess path must turn every failure into an {error, ...} dict;
    nothing should bubble as a raw exception.
    """

    @pytest.mark.asyncio
    async def test_spawn_failure_returns_error_dict(self, isolated_cache, real_pdf, monkeypatch):
        async def _spawn_fail(*args, **kwargs):
            raise FileNotFoundError("bash: not found")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_fail)
        result = await convert_pdf(real_pdf, "test", "spawn-fail-1")
        assert "error" in result
        assert "Could not start" in result["error"]
        assert result["retryable"] is False
        assert "pdf_size_mb" in result

    @pytest.mark.asyncio
    async def test_timeout_kills_process_group_and_returns_error(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # FakeProc whose communicate() never finishes — exactly the
        # failure mode the timeout exists to bound.
        killed_pgids: list[int] = []

        class HangingProc:
            pid = 424242
            returncode = None

            async def communicate(self):
                await asyncio.sleep(3600)

            async def wait(self):
                # Pretend the SIGKILL took effect immediately.
                self.returncode = -9
                return -9

        async def _fake_spawn(*args, **kwargs):
            assert kwargs.get("start_new_session") is True, (
                "convert_pdf must spawn with start_new_session=True so the "
                "whole process tree can be signalled on timeout"
            )
            return HangingProc()

        def _fake_getpgid(pid):
            return pid

        def _fake_killpg(pgid, sig):
            killed_pgids.append(pgid)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        monkeypatch.setattr("academic_tools_mcp.papers.convert.os.getpgid", _fake_getpgid)
        monkeypatch.setattr("academic_tools_mcp.papers.convert.os.killpg", _fake_killpg)
        # Force a tiny timeout via env so the test runs fast.
        monkeypatch.setattr(
            "academic_tools_mcp.papers.convert.config.get",
            lambda key: "0.05" if key == "PDF_CONVERT_TIMEOUT" else None,
        )

        result = await convert_pdf(real_pdf, "test", "timeout-1")

        assert "error" in result
        assert "timed out" in result["error"].lower()
        assert result["retryable"] is False
        assert result["timed_out"] is True
        assert result["timeout_seconds"] == pytest.approx(0.05)
        assert "pdf_size_mb" in result
        assert killed_pgids == [HangingProc.pid], (
            "timeout path must SIGKILL the converter's process group"
        )

    @pytest.mark.asyncio
    async def test_second_caller_gets_busy_while_one_in_flight(self, isolated_cache, monkeypatch):
        # Server runs at most one PDF conversion at a time. The second
        # caller, while another conversion is mid-flight, must get a
        # structured `busy` error — NOT queue, NOT spawn its own
        # subprocess. The first caller's run is unaffected.
        pdf_a = isolated_cache / "a.pdf"
        pdf_a.write_bytes(b"%PDF-1.4 stub a")
        pdf_b = isolated_cache / "b.pdf"
        pdf_b.write_bytes(b"%PDF-1.4 stub b")

        spawn_count = 0
        spawn_started = asyncio.Event()
        release_subprocess = asyncio.Event()

        class HangingProc:
            pid = 313131
            returncode = None

            async def communicate(self):
                # Wait until the test releases us, then return success-ish.
                # We won't actually parse anything because returncode!=0
                # is set below to short-circuit the post-processing.
                await release_subprocess.wait()
                self.returncode = 1
                return b"converter aborted by test", b""

            async def wait(self):
                self.returncode = -9
                return -9

        async def fake_spawn(*args, **kwargs):
            nonlocal spawn_count
            spawn_count += 1
            spawn_started.set()
            return HangingProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)

        # First caller — start it as a background task so we can run
        # the second caller while the first one is still in the lock.
        task_a = asyncio.create_task(convert_pdf(pdf_a, "test", "paper-a"))

        # Wait until the first task has actually entered the subprocess
        # block (i.e. has acquired the global lock). spawn_started fires
        # from inside `async with _global_convert_lock`.
        await spawn_started.wait()

        # Second caller — different paper. Must get busy without spawning.
        result_b = await convert_pdf(pdf_b, "test", "paper-b")
        assert result_b.get("busy") is True
        assert result_b.get("retryable") is True
        assert "already in progress" in result_b["error"]
        assert result_b["in_progress"]["canonical"] == "paper-a"
        assert result_b["in_progress"]["namespace"] == "test"
        assert result_b["in_progress"]["elapsed_seconds"] >= 0
        assert "pdf_size_mb" in result_b

        # Third caller, same paper as the in-flight one — still busy.
        # We deliberately do not collapse same-paper requests; the second
        # caller could observe a half-written cache, so making them retry
        # after the first one finishes is the safe answer.
        result_a2 = await convert_pdf(pdf_a, "test", "paper-a")
        assert result_a2.get("busy") is True

        # Only the first caller ever spawned a subprocess.
        assert spawn_count == 1, (
            f"expected exactly one subprocess spawn under the global "
            f"convert lock, got {spawn_count}"
        )

        # Let the first caller finish so the test doesn't leak the task.
        release_subprocess.set()
        result_a = await task_a
        assert "error" in result_a  # converter exited 1 by design

        # Lock is released — a fresh caller can now proceed (would spawn
        # again if we let it). Just confirm the gate is open.
        assert papers.convert._global_convert_lock.locked() is False
        assert papers.convert._current_conversion is None

    @pytest.mark.asyncio
    async def test_binary_output_does_not_crash(self, isolated_cache, real_pdf, monkeypatch):
        # A converter that crashes can dump binary garbage on stdout.
        # The non-zero exit handler used to call .decode() with strict UTF-8
        # and raise UnicodeDecodeError on those bytes.
        binary_garbage = b"\xff\xfe\xfd boom \xc3\x28 invalid utf-8 \x00\x01"

        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(returncode=1, stdout=binary_garbage)),
        )
        result = await convert_pdf(real_pdf, "test", "binary-out-1")
        assert "error" in result
        assert "exit 1" in result["error"]
        assert result["retryable"] is False


class TestConvertPdfTempDirCleanup:
    """The extraction dir must be removed on every exit path — success *and*
    all four failure paths — so failed conversions don't leak it. The dir is
    a private ``tempfile.mkdtemp`` created by ``papers.convert._make_extraction_dir``;
    these tests monkeypatch that helper to a known path so the fake subprocess
    can populate it and the assertions can check it was cleaned up.
    """

    @pytest.fixture
    def extract_dir(self, tmp_path, monkeypatch):
        # Replace the mkdtemp-based helper with a deterministic dir, populated
        # with a non-.md leftover so the assertion proves the finally removes
        # real content rather than just an absent path.
        d = tmp_path / "extract"

        def _make(canonical):
            d.mkdir(parents=True, exist_ok=True)
            (d / "images").mkdir(exist_ok=True)
            (d / "images" / "fig.png").write_bytes(b"\x89PNG fake")
            return d

        monkeypatch.setattr(papers.convert, "_make_extraction_dir", _make)
        return d

    @pytest.mark.asyncio
    async def test_cleanup_on_spawn_failure(
        self, isolated_cache, real_pdf, extract_dir, monkeypatch
    ):
        async def _spawn_fail(*args, **kwargs):
            raise FileNotFoundError("bash: not found")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_fail)
        result = await convert_pdf(real_pdf, "test", "tmp-spawn-fail")
        assert "error" in result
        assert not extract_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_on_timeout(self, isolated_cache, real_pdf, extract_dir, monkeypatch):
        class HangingProc:
            pid = 525252
            returncode = None

            async def communicate(self):
                await asyncio.sleep(3600)

            async def wait(self):
                self.returncode = -9
                return -9

        async def _fake_spawn(*args, **kwargs):
            return HangingProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        monkeypatch.setattr("academic_tools_mcp.papers.convert.os.getpgid", lambda pid: pid)
        monkeypatch.setattr("academic_tools_mcp.papers.convert.os.killpg", lambda pgid, sig: None)
        monkeypatch.setattr(
            "academic_tools_mcp.papers.convert.config.get",
            lambda key: "0.05" if key == "PDF_CONVERT_TIMEOUT" else None,
        )
        result = await convert_pdf(real_pdf, "test", "tmp-timeout")
        assert result.get("timed_out") is True
        assert not extract_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_on_nonzero_exit(
        self, isolated_cache, real_pdf, extract_dir, monkeypatch
    ):
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(returncode=1, stdout=b"converter blew up")),
        )
        result = await convert_pdf(real_pdf, "test", "tmp-nonzero")
        assert "exit 1" in result["error"]
        assert not extract_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_on_no_markdown(self, isolated_cache, real_pdf, extract_dir, monkeypatch):
        # Converter "succeeds" (exit 0) but emits no .md file (only the
        # leftover the fixture seeded), so the glob finds nothing.
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawning(fake_proc()))
        result = await convert_pdf(real_pdf, "test", "tmp-no-md")
        assert "no markdown output" in result["error"]
        assert not extract_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_on_success(self, isolated_cache, real_pdf, extract_dir, monkeypatch):
        # A converter that "produces" markdown: write a .md into the extraction
        # dir the moment convert_pdf spawns it, mimicking a real run.
        async def _fake_spawn(*args, **kwargs):
            (extract_dir / f"{real_pdf.stem}.md").write_text("## Intro\n\nHello world.")

            return fake_proc()()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        result = await convert_pdf(real_pdf, "test", "tmp-success")
        assert result.get("cached") is False
        assert result["sections"]
        assert not extract_dir.exists()


# ---------------------------------------------------------------------------
# _build_converter_command
# ---------------------------------------------------------------------------


class TestBuildConverterCommand:
    """Tests for the configurable PDF converter command builder."""

    def test_default_is_mineru(self):
        with env():
            cmd = _build_converter_command(Path("/a/b.pdf"), Path("/tmp/out"))
        # Paths with no shell-special chars shlex.quote to themselves (no quotes).
        assert cmd == "mineru -p /a/b.pdf -o /tmp/out"

    def test_named_marker_backend(self):
        with env(PDF_CONVERTER="marker"):
            cmd = _build_converter_command(Path("/a/b.pdf"), Path("/tmp/out"))
        assert cmd == "marker_single /a/b.pdf --output_dir /tmp/out"

    def test_custom_command_template(self):
        # Custom templates use BARE placeholders (values arrive shell-quoted).
        custom = "my-tool convert --src {input} --dst {output_dir}"
        with env(PDF_CONVERTER=custom):
            cmd = _build_converter_command(Path("/a/b.pdf"), Path("/tmp/out"))
        assert cmd == "my-tool convert --src /a/b.pdf --dst /tmp/out"

    def test_venv_activation(self):
        with env(PDF_CONVERTER="mineru", PDF_CONVERTER_VENV="~/.venvs/mineru"):
            cmd = _build_converter_command(Path("/a/b.pdf"), Path("/tmp/out"))
        assert "source" in cmd
        assert ".venvs/mineru/bin/activate" in cmd
        assert cmd.endswith("mineru -p /a/b.pdf -o /tmp/out")

    def test_no_venv_by_default(self):
        with env(PDF_CONVERTER="marker"):
            cmd = _build_converter_command(Path("/a/b.pdf"), Path("/tmp/out"))
        assert "source" not in cmd
        assert "activate" not in cmd


# ---------------------------------------------------------------------------
# _resolve_convert_timeout / _resolve_fast_convert_timeout
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env_var", "resolve", "default"),
    [
        ("PDF_CONVERT_TIMEOUT", _resolve_convert_timeout, _DEFAULT_PDF_CONVERT_TIMEOUT),
        ("PDF_FAST_CONVERT_TIMEOUT", _resolve_fast_convert_timeout, _DEFAULT_FAST_CONVERT_TIMEOUT),
    ],
    ids=["full", "fast"],
)
class TestResolveConvertTimeout:
    """PDF_CONVERT_TIMEOUT and PDF_FAST_CONVERT_TIMEOUT parsing — bad input must never raise."""

    def test_unset_uses_default(self, env_var, resolve, default):
        with env(**{env_var: None}):
            assert resolve() == default

    def test_explicit_seconds(self, env_var, resolve, default):
        with env(**{env_var: "600"}):
            assert resolve() == 600.0

    def test_float_seconds(self, env_var, resolve, default):
        with env(**{env_var: "90.5"}):
            assert resolve() == 90.5

    def test_zero_disables(self, env_var, resolve, default):
        with env(**{env_var: "0"}):
            assert resolve() is None

    def test_negative_disables(self, env_var, resolve, default):
        with env(**{env_var: "-1"}):
            assert resolve() is None

    def test_word_disables(self, env_var, resolve, default):
        for word in ("none", "off", "disabled", "NONE", "Off"):
            with env(**{env_var: word}):
                assert resolve() is None, word

    def test_garbage_falls_back_to_default(self, env_var, resolve, default):
        with env(**{env_var: "not-a-number"}):
            assert resolve() == default

    def test_non_finite_falls_back_to_default(self, env_var, resolve, default):
        """``float("nan")`` is neither ``> 0`` nor ``<= 0``."""
        for word in ("nan", "inf", "-inf"):
            with env(**{env_var: word}):
                assert resolve() == default, word


# ---------------------------------------------------------------------------
# _build_fast_converter_command
# ---------------------------------------------------------------------------


class TestBuildFastConverterCommand:
    """The fast extractor command builder mirrors the full one but emits to
    stdout and has no output-dir. {python} expands to the server interpreter.
    """

    def test_default_is_pdftotext(self):
        with env():
            cmd = _build_fast_converter_command(Path("/a/b.pdf"))
        assert cmd == "pdftotext -layout /a/b.pdf -"

    def test_named_pymupdf_uses_server_interpreter(self):
        import sys

        with env(PDF_FAST_CONVERTER="pymupdf"):
            cmd = _build_fast_converter_command(Path("/a/b.pdf"))
        assert cmd == (f"{shlex.quote(sys.executable)} -m academic_tools_mcp.fast_extract /a/b.pdf")

    def test_custom_command_template(self):
        # Bare placeholder per the shell-quoted-substitution contract.
        custom = "my-extractor --src {input}"
        with env(PDF_FAST_CONVERTER=custom):
            cmd = _build_fast_converter_command(Path("/a/b.pdf"))
        assert cmd == "my-extractor --src /a/b.pdf"


# ---------------------------------------------------------------------------
# convert_pdf(mode="fast")
# ---------------------------------------------------------------------------


class TestConvertPdfFastMode:
    """Fast mode: lightweight stdout-capturing extraction that runs outside
    the global conversion lock and tags its output conversion_mode='fast'.
    """

    @staticmethod
    def _stdout_proc(text: bytes, returncode: int = 0, stderr: bytes = b""):
        return fake_proc(returncode=returncode, stdout=text, stderr=stderr)

    @pytest.mark.asyncio
    async def test_fast_extraction_caches_markdown_and_sections(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        proc_cls = self._stdout_proc(b"## Intro\n\nHello from pdftotext.")

        async def _fake_spawn(*args, **kwargs):
            return proc_cls()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        result = await convert_pdf(real_pdf, "test", "fast-1", mode="fast")

        assert result["cached"] is False
        assert result["conversion_mode"] == "fast"
        assert result["sections"]

        # Markdown landed in the cache and the section index carries the
        # checksum plus the conversion_mode tag.
        md_path = stems.markdown_path("test", "fast-1")
        assert md_path.exists()
        cached = cache.get("test", "sections", stems.sections_key("fast-1"))
        assert cached["conversion_mode"] == "fast"
        assert cached["markdown_checksum"] == markdown_checksum(md_path)

    @pytest.mark.asyncio
    async def test_fast_mode_runs_outside_global_lock(self, isolated_cache, real_pdf, monkeypatch):
        # Hold the global convert lock — a full conversion would get `busy`.
        # Fast mode must succeed anyway because it never takes the lock.
        monkeypatch.setattr(papers.convert, "_global_convert_lock", asyncio.Lock())
        monkeypatch.setattr(papers.convert, "_current_conversion", None)
        await papers.convert._global_convert_lock.acquire()
        try:
            proc_cls = self._stdout_proc(b"Plain extracted text.")

            async def _fake_spawn(*args, **kwargs):
                return proc_cls()

            monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
            result = await convert_pdf(real_pdf, "test", "fast-nolock", mode="fast")

            assert result.get("busy") is not True
            assert result["conversion_mode"] == "fast"
            assert result["cached"] is False
        finally:
            papers.convert._global_convert_lock.release()

    @pytest.mark.asyncio
    async def test_fast_mode_cached_markdown_skips_subprocess(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # Seed the markdown cache, then assert the subprocess is never spawned.
        md_path = stems.markdown_path("test", "fast-cached")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("## Cached\n\nAlready converted.")

        async def _fail(*args, **kwargs):
            raise AssertionError("fast mode must not spawn when markdown is cached")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail)
        result = await convert_pdf(real_pdf, "test", "fast-cached", mode="fast")
        assert result["cached"] is True
        assert result["sections"]

    @pytest.mark.asyncio
    async def test_fast_convert_cached_preserves_full_conversion_mode(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # _convert_fast's cached re-check fires when a racing writer creates
        # the markdown after convert_pdf's top-level cache miss. In that window
        # it must NOT relabel a previously FULL-converted paper as degraded
        # "fast". Call _convert_fast directly to exercise exactly that branch.
        ns, canonical = "test", "fast-preserve-full"
        md_path = stems.markdown_path(ns, canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("## Intro\n\nFull-quality body.")
        cache.put(
            ns,
            "sections",
            stems.sections_key(canonical),
            {
                "sections": papers.parse_sections(md_path.read_text()),
                "markdown_checksum": markdown_checksum(md_path),
                "conversion_mode": "full",
            },
        )

        async def _fail(*args, **kwargs):
            raise AssertionError("must not spawn when markdown is cached")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail)
        result = await papers.convert._convert_fast(real_pdf, ns, canonical, md_path, 0.1)
        assert result["cached"] is True
        assert result["conversion_mode"] == "full"
        # And the recorded mode in the sections cache stays "full".
        cached = cache.get(ns, "sections", stems.sections_key(canonical))
        assert cached["conversion_mode"] == "full"

    @pytest.mark.asyncio
    async def test_fast_mode_nonzero_exit_returns_error(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        proc_cls = self._stdout_proc(b"", returncode=2, stderr=b"pdftotext: boom")

        async def _fake_spawn(*args, **kwargs):
            return proc_cls()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        result = await convert_pdf(real_pdf, "test", "fast-fail", mode="fast")
        assert "error" in result
        assert "exit 2" in result["error"]
        assert result["retryable"] is False
        assert result["conversion_mode"] == "fast"

    @pytest.mark.asyncio
    async def test_fast_mode_empty_output_returns_error(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # Exit 0 but whitespace-only stdout (e.g. a scanned image-only PDF).
        proc_cls = self._stdout_proc(b"   \n\f\n  ", returncode=0)

        async def _fake_spawn(*args, **kwargs):
            return proc_cls()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        result = await convert_pdf(real_pdf, "test", "fast-empty", mode="fast")
        assert "error" in result
        assert "no text" in result["error"]
        assert result["conversion_mode"] == "fast"
        # Nothing should have been cached.
        assert not stems.markdown_path("test", "fast-empty").exists()

    @pytest.mark.asyncio
    async def test_fast_mode_spawn_failure_returns_error(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        async def _spawn_fail(*args, **kwargs):
            raise FileNotFoundError("pdftotext: not found")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_fail)
        result = await convert_pdf(real_pdf, "test", "fast-spawn", mode="fast")
        assert "error" in result
        assert "Could not start" in result["error"]
        assert result["retryable"] is False
        assert result["conversion_mode"] == "fast"

    @pytest.mark.asyncio
    async def test_fast_mode_timeout_kills_and_returns_error(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        killed_pgids: list[int] = []

        class HangingProc:
            pid = 717171
            returncode = None

            async def communicate(self):
                await asyncio.sleep(3600)

            async def wait(self):
                self.returncode = -9
                return -9

        async def _fake_spawn(*args, **kwargs):
            assert kwargs.get("start_new_session") is True
            return HangingProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_spawn)
        monkeypatch.setattr("academic_tools_mcp.papers.convert.os.getpgid", lambda pid: pid)
        monkeypatch.setattr(
            "academic_tools_mcp.papers.convert.os.killpg",
            lambda pgid, sig: killed_pgids.append(pgid),
        )
        monkeypatch.setattr(
            "academic_tools_mcp.papers.convert.config.get",
            lambda key: "0.05" if key == "PDF_FAST_CONVERT_TIMEOUT" else None,
        )
        result = await convert_pdf(real_pdf, "test", "fast-timeout", mode="fast")
        assert result.get("timed_out") is True
        assert result["conversion_mode"] == "fast"
        assert result["retryable"] is False
        assert killed_pgids == [HangingProc.pid]


# ---------------------------------------------------------------------------
# The transforms convert_pdf applies to converter output
# ---------------------------------------------------------------------------


class TestFinalizeMarkdown:
    """``_finalize_markdown``'s two rewrites, previously asserted nowhere.

    ``manual.import_markdown`` pins the *opposite* side (an operator's own file
    is stored verbatim), which left the converter side — the one that runs on
    every conversion — unguarded.
    """

    def _finalize(self, raw):
        md_path = stems.markdown_path("test", "finalize")
        papers.convert._finalize_markdown("test", "finalize", md_path, raw, "full")
        return md_path.read_text(encoding="utf-8")

    def test_image_paths_are_stripped_but_captions_kept(self):
        out = self._finalize("![Figure 1](images/fig1.png)\n")
        assert out == "![Figure 1]()\n"

    def test_a_parenthesised_image_path_does_not_leak_into_the_body(self):
        # A flat ``\([^)]*\)`` stops at the first ``)`` inside the path and
        # leaves ``.png)`` behind as body text the agent reads as content.
        # Converter leaf filenames derive from the PDF stem, and an Elsevier
        # PII DOI carries parentheses.
        raw = "![Figure 1](images/10.1002_(sici)_fig1.png)\n"
        out = self._finalize(raw)
        assert out == "![Figure 1]()\n"
        assert ".png" not in out

    def test_a_bracketed_caption_still_loses_its_path(self):
        # A flat ``\[([^\]]*)\]`` skips this entirely, leaving a path into the
        # deleted extraction dir in agent-visible markdown.
        out = self._finalize("![see [1] for detail](/tmp/x/f.png)\n")
        assert out == "![see [1] for detail]()\n"

    def test_ordinary_links_are_untouched(self):
        out = self._finalize("See [the paper](https://example.org/a).\n")
        assert out == "See [the paper](https://example.org/a).\n"

    def test_trailing_whitespace_is_normalised_per_line(self):
        out = self._finalize("## A   \n\nbody\t\n")
        assert out == "## A\n\nbody\n"


class TestDisabledTimeouts:
    """``PDF_CONVERT_TIMEOUT=none`` (and its fast-mode twin) are documented in
    the README and in the timeout error messages, but the branch they select —
    awaiting ``communicate()`` with no ``wait_for`` around it — had never run.
    """

    def _no_wait_for(self, monkeypatch):
        """Any use of wait_for on this path is the bug under test."""

        async def _fail(*args, **kwargs):
            raise AssertionError("a disabled timeout must not wrap communicate() in wait_for")

        monkeypatch.setattr(asyncio, "wait_for", _fail)

    @pytest.mark.asyncio
    async def test_full_mode_runs_unbounded(self, isolated_cache, real_pdf, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_CONVERT_TIMEOUT", "none")
        assert papers.convert._resolve_convert_timeout() is None

        extract = tmp_path / "extract"
        extract.mkdir()
        (extract / "fake.md").write_text("## Done\n\nbody\n")
        monkeypatch.setattr(papers.convert, "_make_extraction_dir", lambda canonical: extract)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawning(fake_proc()))
        self._no_wait_for(monkeypatch)

        result = await convert_pdf(real_pdf, "test", "unbounded-full")
        assert [s["title"] for s in result["sections"]] == ["Done"]
        assert result["conversion_mode"] == "full"

    @pytest.mark.asyncio
    async def test_fast_mode_runs_unbounded(self, isolated_cache, real_pdf, monkeypatch):
        monkeypatch.setenv("PDF_FAST_CONVERT_TIMEOUT", "0")
        assert papers.convert._resolve_fast_convert_timeout() is None

        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(stdout=b"## Done\n\nbody\n")),
        )
        self._no_wait_for(monkeypatch)

        result = await convert_pdf(real_pdf, "test", "unbounded-fast", mode="fast")
        assert [s["title"] for s in result["sections"]] == ["Done"]
        assert result["conversion_mode"] == "fast"


# ---------------------------------------------------------------------------
# The error contract: shape, provenance, and the values inside it
# ---------------------------------------------------------------------------


class TestErrorShape:
    """Invariant: every ``convert_pdf`` error names the mode that produced it
    and whether retrying can help, so an agent never feature-detects across the
    two paths — the same rule the success shape holds.
    """

    @pytest.mark.asyncio
    async def test_unknown_mode_is_rejected_before_any_work(
        self, isolated_cache, real_pdf, no_spawn
    ):
        # The MCP boundary types this Literal, so only a direct library caller
        # reaches here — and a typo must not start a 20-minute full conversion.
        md_path = stems.markdown_path("test", "bad-mode")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("## A\n\nbody\n", encoding="utf-8")

        result = await convert_pdf(real_pdf, "test", "bad-mode", mode="fasst", force_refresh=True)
        assert "Unknown conversion mode" in result["error"]
        assert result["retryable"] is False
        # No conversion_mode: "fasst" is not in the published vocabulary.
        assert "conversion_mode" not in result
        # The guard sits above the cascade, so nothing was dropped.
        assert md_path.exists(), "a mode typo destroyed the cached markdown"

    @pytest.mark.asyncio
    async def test_missing_pdf_never_names_a_cache_path(self, isolated_cache, tmp_path):
        # No cache filesystem path crosses the MCP boundary, and the tool
        # layer's _strip_internal_paths only drops path-valued *keys*.
        missing = tmp_path / "nope.pdf"
        result = await convert_pdf(missing, "test", "missing")
        assert result["retryable"] is False
        assert str(missing) not in result["error"]
        assert "nope.pdf" not in result["error"]

    @pytest.mark.asyncio
    async def test_a_pdf_unlinked_under_us_is_a_miss(self, isolated_cache, real_pdf, monkeypatch):
        """The size stat has no exists() ahead of it, so a cascade that unlinks
        the PDF mid-call is a clean miss rather than a FileNotFoundError.
        """

        real_stat = Path.stat

        def _gone(self, *args, **kwargs):
            if self == real_pdf:
                raise FileNotFoundError(self)
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", _gone)
        result = await convert_pdf(real_pdf, "test", "vanished")
        assert result["error"] == "PDF not found in the cache."
        assert result["retryable"] is False

    @pytest.mark.asyncio
    async def test_full_mode_failures_are_tagged_full(self, isolated_cache, real_pdf, monkeypatch):
        monkeypatch.setattr(
            asyncio, "create_subprocess_exec", spawning(fake_proc(returncode=1, stderr=b"boom"))
        )
        result = await convert_pdf(real_pdf, "test", "tagged-full")
        assert result["conversion_mode"] == "full"
        assert result["retryable"] is False

    @pytest.mark.asyncio
    async def test_busy_defaults_when_the_snapshot_is_already_cleared(self):
        """The window between clearing ``_current_conversion`` and releasing the
        lock: the unlocked read must degrade to placeholders, never crash.
        """
        result = _busy_error(3.14159)
        assert result["busy"] is True
        assert result["conversion_mode"] == "full"
        assert result["in_progress"] == {
            "namespace": "unknown",
            "canonical": "unknown",
            "elapsed_seconds": 0.0,
        }
        # Rounded for the agent, not echoed at full float precision.
        assert result["pdf_size_mb"] == 3.1
        assert "unknown/unknown" in result["error"]

    @pytest.mark.asyncio
    async def test_pdf_size_is_reported_in_rounded_megabytes(
        self, isolated_cache, tmp_path, monkeypatch
    ):
        pdf = tmp_path / "big.pdf"
        pdf.write_bytes(b"%PDF-1.4" + b"x" * (3 * 1024 * 1024 - 8))  # exactly 3.0 MB
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawning(fake_proc(returncode=1)))
        result = await convert_pdf(pdf, "test", "sized")
        assert result["pdf_size_mb"] == 3.0
        assert "3.0 MB" not in result["error"]  # non-zero exit doesn't interpolate size


# ---------------------------------------------------------------------------
# Fast-mode plumbing the end-to-end tests don't pin
# ---------------------------------------------------------------------------


class TestFastModeOutputHandling:
    @pytest.mark.asyncio
    async def test_a_form_feed_becomes_a_line_break(self, isolated_cache, real_pdf, monkeypatch):
        # pdftotext separates pages with a form-feed; left in, it lands in the
        # cached markdown and in every section body the agent reads.
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(stdout=b"## A\n\npage one\f## B\n\npage two")),
        )
        result = await convert_pdf(real_pdf, "test", "formfeed", mode="fast")
        assert "error" not in result
        text = stems.markdown_path("test", "formfeed").read_text(encoding="utf-8")
        assert "\f" not in text
        assert "page one\n## B" in text

    @pytest.mark.asyncio
    async def test_undecodable_stdout_becomes_the_document_without_crashing(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # The fast path caches stdout *as the document*, so a backend emitting
        # a stray non-UTF-8 byte must degrade to a replacement char, not raise.
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(stdout=b"## Intro\n\nca\xc3\x28fe body")),
        )
        result = await convert_pdf(real_pdf, "test", "fast-binary", mode="fast")
        assert "error" not in result, result
        text = stems.markdown_path("test", "fast-binary").read_text(encoding="utf-8")
        assert "fe body" in text

    @pytest.mark.asyncio
    async def test_a_failing_extractor_reports_its_stderr(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        # stderr is where extractors write diagnostics; stdout is the document
        # channel and is usually empty on failure.
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(returncode=2, stdout=b"", stderr=b"pdftotext: boom")),
        )
        result = await convert_pdf(real_pdf, "test", "fast-stderr", mode="fast")
        assert "pdftotext: boom" in result["error"]

    @pytest.mark.asyncio
    async def test_stdout_is_the_fallback_when_stderr_is_silent(
        self, isolated_cache, real_pdf, monkeypatch
    ):
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(returncode=2, stdout=b"said it on stdout", stderr=b"")),
        )
        result = await convert_pdf(real_pdf, "test", "fast-stdout", mode="fast")
        assert "said it on stdout" in result["error"]

    @pytest.mark.asyncio
    async def test_concurrent_fast_callers_spawn_once(self, isolated_cache, real_pdf, monkeypatch):
        """The per-paper sections lock is the fast path's only serialisation —
        it runs outside the global gate, so without it two callers both spawn
        and race the cache write.
        """
        monkeypatch.setattr(papers.index, "_section_locks", type(papers.index._section_locks)())
        spawns = 0

        async def _spawn(*args, **kwargs):
            nonlocal spawns
            spawns += 1
            await asyncio.sleep(0.01)
            return fake_proc(stdout=b"## Intro\n\nbody")()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
        results = await asyncio.gather(
            *(convert_pdf(real_pdf, "test", "fast-race", mode="fast") for _ in range(3))
        )

        assert spawns == 1, f"the sections lock did not serialise the fast path ({spawns} spawns)"
        assert all("error" not in r for r in results)
        assert [r["conversion_mode"] for r in results] == ["fast"] * 3


class TestModeUpgrade:
    @pytest.mark.asyncio
    async def test_a_full_refresh_upgrades_a_fast_conversion(
        self, isolated_cache, real_pdf, monkeypatch, tmp_path
    ):
        """Both modes write the same cache slot — the module's headline claim.

        Without it, a triage `mode="fast"` extraction would permanently shadow
        the full-quality markdown an agent later asks for.
        """
        monkeypatch.setattr(
            asyncio, "create_subprocess_exec", spawning(fake_proc(stdout=b"plain fast text"))
        )
        first = await convert_pdf(real_pdf, "test", "upgrade", mode="fast")
        assert first["conversion_mode"] == "fast"

        extract = tmp_path / "extract"

        def _make(canonical):
            extract.mkdir(parents=True, exist_ok=True)
            (extract / f"{real_pdf.stem}.md").write_text(
                "# Real Title\n\n## Intro\n\nstructured body\n", encoding="utf-8"
            )
            return extract

        monkeypatch.setattr(papers.convert, "_make_extraction_dir", _make)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawning(fake_proc()))

        second = await convert_pdf(real_pdf, "test", "upgrade", force_refresh=True)

        assert second["conversion_mode"] == "full"
        assert second["cached"] is False
        entry = cache.get("test", "sections", stems.sections_key("upgrade"))
        assert entry["conversion_mode"] == "full"
        assert "structured body" in stems.markdown_path("test", "upgrade").read_text(
            encoding="utf-8"
        )


class TestExtractionDirFailures:
    @pytest.mark.asyncio
    async def test_a_temp_dir_that_cannot_be_created_is_a_setup_error(
        self, isolated_cache, real_pdf, monkeypatch, no_spawn
    ):
        """Nothing was created, so the ``finally`` must not try to remove it."""

        def _boom(canonical):
            raise OSError("read-only /tmp")

        monkeypatch.setattr(papers.convert, "_make_extraction_dir", _boom)
        result = await convert_pdf(real_pdf, "test", "no-tmp")
        assert "Could not start PDF converter subprocess" in result["error"]
        assert "read-only /tmp" in result["error"]
        assert result["retryable"] is False
        assert result["conversion_mode"] == "full"

    @pytest.mark.asyncio
    async def test_the_shallowest_stem_match_wins(
        self, isolated_cache, real_pdf, monkeypatch, tmp_path
    ):
        """Both candidate passes share one ordering. A plain path sort would
        pick the nested file here, the opposite of the fallback's rule.
        """
        extract = tmp_path / "extract"

        def _make(canonical):
            # "auto" is MinerU's own subdirectory name, and it sorts *before*
            # the stem — so a plain path sort picks the nested file here.
            (extract / "auto").mkdir(parents=True, exist_ok=True)
            (extract / f"{real_pdf.stem}.md").write_text("# Top\n\ntop\n", encoding="utf-8")
            (extract / "auto" / f"{real_pdf.stem}.md").write_text(
                "# Nested\n\nnested\n", encoding="utf-8"
            )
            return extract

        monkeypatch.setattr(papers.convert, "_make_extraction_dir", _make)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawning(fake_proc()))

        result = await convert_pdf(real_pdf, "test", "depth-tie")
        text = stems.markdown_path("test", "depth-tie").read_text(encoding="utf-8")
        assert "error" not in result, result
        assert text.startswith("# Top"), (
            "the nested match won a tie the fallback would give the top"
        )


class TestCachedAndFreshShapesAgree:
    @pytest.mark.asyncio
    async def test_a_cached_response_carries_the_keys_a_fresh_one_does(
        self, isolated_cache, tmp_path
    ):
        """Invariant: an agent never feature-detects between cached and fresh.

        The two envelopes are built by different functions — this is what makes
        that claim falsifiable rather than a comment.
        """
        md_path = stems.markdown_path("test", "shape")
        fresh = store_markdown_and_index("test", "shape", md_path, "## A\n\nx\n", "full")
        payload = cache.get("test", "sections", stems.sections_key("shape"))
        cached = _cached_response(md_path, payload)

        assert set(cached) == set(fresh)
        assert cached["cached"] is True and fresh["cached"] is False
        assert cached["conversion_mode"] == fresh["conversion_mode"] == "full"


class TestEveryErrorNamesItsMode:
    """Invariant: an error says which mode failed and whether retrying helps,
    so an agent seeing ``{timed_out, conversion_mode: "fast"}`` knows a fast
    retry is pointless. On an error the tag means "the mode that failed", not
    the provenance of any markdown — nothing was produced.
    """

    def _spawn_fail(self):
        async def _f(*args, **kwargs):
            raise FileNotFoundError("not installed")

        return _f

    @pytest.mark.parametrize(
        ("converter", "proc", "spawn_fails"),
        [
            ("mytool {nope}", None, False),  # malformed template
            ("mytool {input}", None, True),  # spawn failure
            ("mytool {input}", {"returncode": 3, "stderr": b"boom"}, False),  # non-zero exit
            ("mytool {input}", {"returncode": 0, "stdout": b"   "}, False),  # no text
        ],
    )
    @pytest.mark.asyncio
    async def test_fast_errors_are_uniform(
        self, isolated_cache, real_pdf, monkeypatch, converter, proc, spawn_fails
    ):
        monkeypatch.setenv("PDF_FAST_CONVERTER", converter)
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            self._spawn_fail() if spawn_fails else spawning(fake_proc(**(proc or {}))),
        )
        result = await convert_pdf(real_pdf, "test", "uniform-fast", mode="fast")
        assert "error" in result, result
        assert result["retryable"] is False
        assert result["conversion_mode"] == "fast"
        assert "pdf_size_mb" in result

    @pytest.mark.parametrize(
        ("converter", "proc", "spawn_fails"),
        [
            ("mytool {nope}", None, False),
            ("mytool {input}", None, True),
            ("mytool {input} {output_dir}", {"returncode": 3, "stderr": b"boom"}, False),
            ("mytool {input} {output_dir}", {"returncode": 0}, False),  # no markdown
        ],
    )
    @pytest.mark.asyncio
    async def test_full_errors_are_uniform(
        self, isolated_cache, real_pdf, monkeypatch, converter, proc, spawn_fails
    ):
        monkeypatch.setenv("PDF_CONVERTER", converter)
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            self._spawn_fail() if spawn_fails else spawning(fake_proc(**(proc or {}))),
        )
        result = await convert_pdf(real_pdf, "test", "uniform-full")
        assert "error" in result, result
        assert result["retryable"] is False
        assert result["conversion_mode"] == "full"
        assert "pdf_size_mb" in result


# ---------------------------------------------------------------------------
# convert_markup: a provider's own markup, no subprocess
# ---------------------------------------------------------------------------

_RENDERING = (
    '<article class="ltx_document"><h1 class="ltx_title ltx_title_document">T</h1>'
    '<section><h2 class="ltx_title ltx_title_section">1 Intro</h2><p>Body.</p></section>'
    "</article>"
)


def _fetching(*results):
    """A ``fetch`` closure answering each call with the next result; counts calls."""
    calls = []

    async def fetch():
        calls.append(1)
        return results[len(calls) - 1]

    return fetch, calls


class TestConvertHtml:
    @pytest.mark.asyncio
    async def test_a_rendering_is_stored_as_html_provenance(self):
        fetch, _ = _fetching({"markup": _RENDERING})

        result = await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html")

        assert result["conversion_mode"] == "html"
        assert result["cached"] is False
        assert result["sections_detected"] is True
        assert [s["title"] for s in result["sections"]] == ["1 Intro"]
        md = stems.markdown_path("arxiv", "2301.00001").read_text(encoding="utf-8")
        assert md.startswith("# T\n\n## 1 Intro\n\nBody.")
        assert papers.recorded_conversion_mode("arxiv", "2301.00001") == "html"

    @pytest.mark.asyncio
    async def test_cached_markdown_never_fetches(self):
        stems.markdown_path("arxiv", "2301.00001").parent.mkdir(parents=True, exist_ok=True)
        store_markdown_and_index(
            "arxiv", "2301.00001", stems.markdown_path("arxiv", "2301.00001"), "## A\n\nb\n", "full"
        )
        fetch, calls = _fetching({"markup": _RENDERING})

        result = await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html")

        assert calls == []
        assert result["cached"] is True
        assert result["conversion_mode"] == "full"

    @pytest.mark.asyncio
    async def test_force_refresh_replaces_cached_markdown(self):
        fetch, calls = _fetching(
            {"markup": _RENDERING}, {"markup": _RENDERING.replace("Body", "New")}
        )

        await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html")
        result = await papers.convert_markup(
            "arxiv", "2301.00001", fetch, mode="html", force_refresh=True
        )

        assert len(calls) == 2
        assert result["cached"] is False
        assert "New." in stems.markdown_path("arxiv", "2301.00001").read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "failure",
        [
            {"error": "No HTML rendering", "not_found": True},
            {"error": "arXiv server error (HTTP 503).", "retryable": True},
        ],
    )
    @pytest.mark.asyncio
    async def test_a_forced_refresh_that_fails_keeps_the_cached_markdown(self, failure):
        """Regression: a failed forced refresh deleted the markdown."""
        md_path = stems.markdown_path("arxiv", "2301.00001")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        store_markdown_and_index("arxiv", "2301.00001", md_path, "## A\n\nb\n", "imported")
        fetch, _ = _fetching(failure)

        await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html", force_refresh=True)

        assert md_path.read_text(encoding="utf-8") == "## A\n\nb\n"
        assert papers.recorded_conversion_mode("arxiv", "2301.00001") == "imported"

    @pytest.mark.asyncio
    async def test_a_definitive_miss_is_none_so_the_caller_falls_back(self):
        fetch, _ = _fetching({"error": "No HTML rendering", "not_found": True})

        assert await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html") is None
        assert not stems.markdown_path("arxiv", "2301.00001").exists()

    @pytest.mark.asyncio
    async def test_a_transient_failure_names_the_html_mode(self):
        fetch, _ = _fetching({"error": "arXiv server error (HTTP 503).", "retryable": True})

        result = await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html")

        assert result == {
            "error": "arXiv server error (HTTP 503).",
            "retryable": True,
            "conversion_mode": "html",
        }

    @pytest.mark.parametrize("html", ['<article class="ltx_document"></article>', "   "])
    @pytest.mark.asyncio
    async def test_a_rendering_with_no_text_is_none(self, html):
        fetch, _ = _fetching({"markup": html})

        assert await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html") is None

    @pytest.mark.asyncio
    async def test_nesting_past_the_renderer_stack_is_none_not_a_raise(self):
        deep = '<article class="ltx_document">' + "<span>" * 5000 + "x" + "</span>" * 5000
        fetch, _ = _fetching({"markup": deep})

        assert await papers.convert_markup("arxiv", "2301.00001", fetch, mode="html") is None


_JATS = (
    "<article><front><article-meta><title-group><article-title>T</article-title>"
    "</title-group></article-meta></front><body><sec><title>1 Intro</title><p>Body.</p>"
    "</sec></body></article>"
)


class TestConvertMarkupJats:
    @pytest.mark.asyncio
    async def test_jats_is_rendered_and_stored_as_jats_provenance(self):
        fetch, _ = _fetching({"markup": _JATS})

        result = await papers.convert_markup("biorxiv", "10.1101/x", fetch, mode="jats")

        assert result["conversion_mode"] == "jats"
        assert [s["title"] for s in result["sections"]] == ["1 Intro"]
        md = stems.markdown_path("biorxiv", "10.1101/x").read_text(encoding="utf-8")
        assert md.startswith("# T\n\n## 1 Intro\n\nBody.")
        assert papers.recorded_conversion_mode("biorxiv", "10.1101/x") == "jats"

    @pytest.mark.asyncio
    async def test_a_transient_failure_names_the_jats_mode(self):
        fetch, _ = _fetching({"error": "bioRxiv HTTP 503", "retryable": True})

        result = await papers.convert_markup("biorxiv", "10.1101/x", fetch, mode="jats")

        assert result == {"error": "bioRxiv HTTP 503", "retryable": True, "conversion_mode": "jats"}

    @pytest.mark.asyncio
    async def test_xml_that_does_not_parse_is_none_so_the_caller_falls_back(self):
        fetch, _ = _fetching({"markup": "<article><body>"})

        assert await papers.convert_markup("biorxiv", "10.1101/x", fetch, mode="jats") is None
        assert not stems.markdown_path("biorxiv", "10.1101/x").exists()


class TestAConversionThatCannotStoreItsMarkdown:
    """The write is the last step, after the converter has already run.

    Failing it is still a conversion failure, so it owes ``convert_pdf``'s error
    keys — including ``pdf_size_mb``, which the caller has by then and the shared
    writer does not.
    """

    @pytest.mark.asyncio
    async def test_fast_mode_reports_the_size_it_already_measured(
        self, isolated_cache, real_pdf, monkeypatch, full_disk
    ):
        monkeypatch.setattr(
            asyncio,
            "create_subprocess_exec",
            spawning(fake_proc(returncode=0, stdout=b"## Intro\n\nbody\n")),
        )

        result = await convert_pdf(real_pdf, "test", "fast-enospc", mode="fast")

        assert result["retryable"] is True
        assert result["conversion_mode"] == "fast"
        assert result["pdf_size_mb"] == round(real_pdf.stat().st_size / (1024 * 1024), 1)
        assert not stems.markdown_path("test", "fast-enospc").exists()

    @pytest.mark.asyncio
    async def test_a_path_with_no_pdf_to_size_omits_the_key(self, isolated_cache, tmp_path):
        """``pdf_size_mb`` is not defaulted to 0.0 — the markup and import paths
        never sized a PDF, and a zero there would read as one."""
        md_path = stems.markdown_path("test", "no-pdf")
        md_path.parent.mkdir(parents=True, exist_ok=True)

        result = store_markdown_and_index(
            "test", "no-pdf", md_path, "# A\n\nbad \ud800 surrogate\n", "html"
        )

        assert "error" in result
        assert "pdf_size_mb" not in result


class TestConverterSubprocessPlumbing:
    @pytest.fixture
    def pdf(self, tmp_path):
        # PDF_CONVERTER_VENV / PDF_CONVERT_TIMEOUT are cleared by conftest's
        # `_scrub_config_env`, not here.
        p = tmp_path / "paper.pdf"
        p.write_bytes(b"%PDF-1.4\n")
        return p

    @pytest.mark.asyncio
    async def test_a_chatty_converter_cannot_bury_its_error(self, pdf, monkeypatch):
        # The command used to be wrapped as `{cmd} 2>&1`, merging stderr into
        # stdout and leaving the stderr pipe permanently empty. The error
        # message is `stdout + stderr` truncated to its last 500 chars, so a
        # converter that keeps logging after it fails pushed its own error out
        # of that window. Separated, stderr is appended last and survives.
        monkeypatch.setenv(
            "PDF_CONVERTER",
            ">&2 echo 'REAL_ERROR_HERE'; python3 -c \"print('progress line ' * 200)\"; exit 3",
        )

        result = await papers.convert_pdf(pdf, "manual", "paper")

        assert "error" in result
        assert "REAL_ERROR_HERE" in result["error"], (
            "the converter's actual error was buried by its own stdout chatter"
        )

    @pytest.mark.asyncio
    async def test_stdout_diagnostics_still_reach_the_error(self, pdf, monkeypatch):
        monkeypatch.setenv("PDF_CONVERTER", "echo 'STDOUT_DIAGNOSTIC'; exit 4")

        result = await papers.convert_pdf(pdf, "manual", "paper")

        assert "STDOUT_DIAGNOSTIC" in result["error"]
        assert "exit 4" in result["error"]

    @pytest.mark.asyncio
    async def test_stderr_is_captured_separately(self, pdf, monkeypatch):
        # The command used to be wrapped as `{cmd} 2>&1`. That was worse than
        # "stderr is always empty": `;` and `&&` bind tighter than the
        # redirect, so it merged streams only for a *single-command*
        # converter. With PDF_CONVERTER_VENV set — `source ... && {cmd}` —
        # the redirect attached to whatever the last command happened to be,
        # so whether stderr was captured depended on the shape of the
        # operator's converter string.
        captured = {}
        real = asyncio.create_subprocess_exec

        async def spy(*args, **kwargs):
            proc = await real(*args, **kwargs)
            real_comm = proc.communicate

            async def communicate():
                out, err = await real_comm()
                captured["stdout"], captured["stderr"] = out, err
                return out, err

            proc.communicate = communicate
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
        # One simple command: `;` and `&&` bind tighter than a redirect, so a
        # compound command would leave stderr intact even with `2>&1` and the
        # test could not tell the two apart.
        monkeypatch.setenv(
            "PDF_CONVERTER",
            "python3 -c \"import sys; sys.stderr.write('ONLY_ON_STDERR'); sys.exit(5)\"",
        )

        await papers.convert_pdf(pdf, "manual", "paper")

        assert b"ONLY_ON_STDERR" in captured["stderr"]
        assert b"ONLY_ON_STDERR" not in (captured["stdout"] or b"")

    @pytest.mark.asyncio
    async def test_output_choice_does_not_depend_on_filesystem_order(
        self, pdf, monkeypatch, tmp_path
    ):
        # MinerU emits several .md files per run. `list(glob(...))` returns
        # them in filesystem order, so which one *became* the paper was
        # arbitrary. Feed a deliberately hostile order and assert the
        # shallowest-then-alphabetical file still wins.
        monkeypatch.setenv(
            "PDF_CONVERTER",
            "mkdir -p {output_dir}/nested && "
            "printf '# Nested\\n\\nnested body\\n' > {output_dir}/nested/aaa.md && "
            "printf '# Top\\n\\ntop body\\n' > {output_dir}/zzz.md",
        )

        real_glob = Path.glob

        def hostile_glob(self, pattern):
            # Ascending path order puts "<dir>/nested/aaa.md" before
            # "<dir>/zzz.md", so an unsorted `list(glob(...))[0]` picks the
            # nested one. The fix sorts by depth first, so the top-level file
            # must still win.
            return iter(sorted(real_glob(self, pattern)))

        monkeypatch.setattr(Path, "glob", hostile_glob)

        result = await papers.convert_pdf(pdf, "manual", "paper")

        assert "error" not in result, result
        first_line = Path(result["markdown_path"]).read_text(encoding="utf-8").split("\n")[0]
        assert first_line == "# Top", f"picked {first_line!r} under a hostile glob order"

    @pytest.mark.asyncio
    async def test_the_mineru_layout_picks_auto_over_ocr(self, pdf, monkeypatch):
        # MinerU emits <output_dir>/<stem>/{auto,ocr,txt}/<stem>.md. All are at
        # equal depth, so the name tie-break decides — and it must decide the
        # same way every run.
        monkeypatch.setenv(
            "PDF_CONVERTER",
            "mkdir -p {output_dir}/paper/auto {output_dir}/paper/ocr && "
            "printf '# Auto\\n\\nauto body\\n' > {output_dir}/paper/auto/paper.md && "
            "printf '# Ocr\\n\\nocr body\\n' > {output_dir}/paper/ocr/paper.md",
        )

        result = await papers.convert_pdf(pdf, "manual", "paper")

        assert "error" not in result, result
        assert Path(result["markdown_path"]).read_text(encoding="utf-8").startswith("# Auto")

    @pytest.mark.asyncio
    async def test_exact_stem_match_is_preferred(self, pdf, monkeypatch):
        monkeypatch.setenv(
            "PDF_CONVERTER",
            "printf '# Other\\n\\nother\\n' > {output_dir}/aaa.md && "
            "printf '# Exact\\n\\nexact\\n' > {output_dir}/paper.md",
        )

        result = await papers.convert_pdf(pdf, "manual", "paper")

        assert "error" not in result, result
        assert Path(result["markdown_path"]).read_text(encoding="utf-8").startswith("# Exact")


# ---------------------------------------------------------------------------
# Template errors and subprocess cancellation
# ---------------------------------------------------------------------------


class TestConverterTemplateErrors:
    """``str.format`` raises KeyError / IndexError / ValueError on a bad
    template, none of which is an OSError — so a typo'd PDF_CONVERTER escaped
    convert_paper as a raw exception. The fast path had no ``try`` at all.
    """

    @pytest.mark.parametrize(
        "template",
        [
            "mytool --in {input} --out {outputdir}",  # unknown placeholder
            "mytool --in {0}",  # positional
            "mytool --in {input",  # unbalanced brace
            "mytool --in {input.nope}",  # attribute access -> AttributeError
            "mytool --in {input[nope]}",  # subscript -> TypeError
            "mytool --in {input:>99999999999999}",  # width spec -> MemoryError
        ],
    )
    def test_full_builder_raises_named_error(self, monkeypatch, template, tmp_path):
        monkeypatch.setenv("PDF_CONVERTER", template)
        with pytest.raises(papers.convert.ConverterTemplateError) as exc:
            papers.convert._build_converter_command(tmp_path / "x.pdf", tmp_path / "out")
        assert "PDF_CONVERTER" in str(exc.value)

    @pytest.mark.parametrize(
        "template",
        ["mytool {nope}", "mytool {input", "mytool {input.nope}", "mytool {input[nope]}"],
    )
    def test_fast_builder_raises_named_error(self, monkeypatch, template, tmp_path):
        monkeypatch.setenv("PDF_FAST_CONVERTER", template)
        with pytest.raises(papers.convert.ConverterTemplateError) as exc:
            papers.convert._build_fast_converter_command(tmp_path / "x.pdf")
        assert "PDF_FAST_CONVERTER" in str(exc.value)

    def test_error_names_the_valid_placeholders(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_CONVERTER", "mytool {wrong}")
        with pytest.raises(papers.convert.ConverterTemplateError) as exc:
            papers.convert._build_converter_command(tmp_path / "x.pdf", tmp_path / "out")
        assert "{input}" in str(exc.value) and "{output_dir}" in str(exc.value)

    def test_valid_templates_still_build(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_CONVERTER", "mytool --in {input} --out {output_dir}")
        cmd = papers.convert._build_converter_command(tmp_path / "x.pdf", tmp_path / "out")
        assert "x.pdf" in cmd and "out" in cmd

    def test_literal_braces_can_be_doubled(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_CONVERTER", "mytool {{literal}} {input} {output_dir}")
        cmd = papers.convert._build_converter_command(tmp_path / "x.pdf", tmp_path / "out")
        assert "{literal}" in cmd

    @pytest.mark.asyncio
    async def test_bad_fast_template_returns_error_contract(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_FAST_CONVERTER", "mytool {nope}")
        pdf = tmp_path / "p.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")

        result = await papers.convert_pdf(pdf, "manual", "p", mode="fast")

        assert "error" in result
        assert result["retryable"] is False
        assert "PDF_FAST_CONVERTER" in result["error"]

    @pytest.mark.asyncio
    async def test_bad_full_template_returns_error_contract(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PDF_CONVERTER", "mytool {nope}")
        pdf = tmp_path / "p.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")

        result = await papers.convert_pdf(pdf, "manual", "p")

        assert "error" in result
        assert result["retryable"] is False


class TestCancellationKillsTheConverter:
    """On CancelledError the ``finally`` removed the extraction dir and released
    the conversion lock, but nothing signalled the subprocess — a MinerU run
    kept pinning CPU/GPU with its output directory deleted underneath it.
    """

    @pytest.mark.asyncio
    async def test_kill_process_group_reaps_a_live_process(self):
        proc = await asyncio.create_subprocess_exec("sleep", "60", start_new_session=True)
        assert proc.returncode is None

        await papers.convert._kill_process_group(proc)

        assert proc.returncode is not None, "process was not reaped"

    @pytest.mark.asyncio
    async def test_kill_process_group_is_safe_on_a_reaped_process(self):
        proc = await asyncio.create_subprocess_exec("true", start_new_session=True)
        await proc.wait()
        await papers.convert._kill_process_group(proc)

    @pytest.mark.parametrize(
        ("env_var", "mode"),
        [
            pytest.param("PDF_CONVERTER", "full", id="full"),
            pytest.param("PDF_FAST_CONVERTER", "fast", id="fast"),
        ],
    )
    @pytest.mark.asyncio
    async def test_cancelling_a_conversion_kills_the_subprocess(
        self, monkeypatch, tmp_path, env_var, mode
    ):
        pdf = tmp_path / "p.pdf"
        pdf.write_bytes(b"%PDF-1.4\n")
        monkeypatch.setenv(env_var, "sleep 60")

        started: list[object] = []
        real_exec = asyncio.create_subprocess_exec

        async def spy(*args, **kwargs):
            proc = await real_exec(*args, **kwargs)
            started.append(proc)
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)

        task = asyncio.create_task(papers.convert_pdf(pdf, "manual", "p", mode=mode))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if started:
                break
        assert started, f"{mode} converter never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        proc = started[0]
        assert proc.returncode is not None, f"{mode} converter was orphaned on cancellation"
        assert proc.returncode in (-signal.SIGKILL, signal.SIGKILL, 137, -9)
