"""Running a PDF converter and turning its output into cached markdown.

Two modes share one cache slot, so a later ``mode="full"`` + ``force_refresh``
upgrades a fast conversion:

* **full** — the heavy converter (MinerU/Marker, ``PDF_CONVERTER``) under a
  global single-conversion gate. A second concurrent caller gets a structured
  ``busy`` error rather than queueing.
* **fast** — a lightweight stdout-capturing text extractor
  (``PDF_FAST_CONVERTER``) outside that gate. Deliberately degraded: plain
  text, no tables, equations, figures or real headings.

Every backend is spawned through ``bash -c`` with shlex-quoted substitutions, so
templates carry **bare** ``{input}`` / ``{output_dir}`` (full only) / ``{python}``
placeholders — quoting them yourself double-quotes an already-quoted value.
"""

import asyncio
import contextlib
import os
import re
import shlex
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple

from ..store.stems import markdown_path, safe_stem
from ..util import config
from . import jats, latexml
from .index import (
    drop_derived,
    reparse_sections_locked,
    sections_lock,
    store_markdown_and_index,
)

# Generous: a CPU-only MinerU run on a big PDF legitimately takes 20+ minutes.
_DEFAULT_PDF_CONVERT_TIMEOUT = 1800.0

# Tight: text-only extraction is seconds, not minutes.
_DEFAULT_FAST_CONVERT_TIMEOUT = 120.0

# One full conversion server-wide: several pinning a CPU/GPU just thrash.
_global_convert_lock = asyncio.Lock()
_current_conversion: dict[str, Any] | None = None


# Built-in PDF_CONVERTER backends.
_CONVERTERS: dict[str, str] = {
    "mineru": "mineru -p {input} -o {output_dir}",
    "marker": "marker_single {input} --output_dir {output_dir}",
}

# Built-in PDF_FAST_CONVERTER backends. {python} points the bundled pymupdf
# runner at the env where the optional `[fast]` extra is installed.
_FAST_CONVERTERS: dict[str, str] = {
    "pdftotext": "pdftotext -layout {input} -",
    "pymupdf": "{python} -m academic_tools_mcp.fast_extract {input}",
}


def _busy_error(pdf_size_mb: float) -> dict[str, Any]:
    """Build the response for a caller that hit the global conversion gate.

    Names what is running and for how long, so an agent can back off or move on.
    Reads ``_current_conversion`` unlocked, once: nothing here awaits, so the snapshot
    cannot change underfoot; the defaults answer "unknown/unknown, 0s" rather than
    crashing if it is ever read cleared.
    """
    snapshot = _current_conversion or {}
    started_at = snapshot.get("started_at")
    elapsed = (time.monotonic() - started_at) if started_at is not None else 0.0
    canonical = snapshot.get("canonical", "unknown")
    namespace = snapshot.get("namespace", "unknown")
    return {
        "error": (
            f"PDF conversion already in progress for {namespace}/{canonical} "
            f"({elapsed:.0f}s elapsed). The server runs at most one conversion "
            "at a time; retry shortly."
        ),
        "retryable": True,
        "busy": True,
        "conversion_mode": "full",
        "in_progress": {
            "namespace": namespace,
            "canonical": canonical,
            "elapsed_seconds": round(elapsed, 1),
        },
        "pdf_size_mb": round(pdf_size_mb, 1),
    }


def _resolve_timeout(env_var: str, default: float) -> float | None:
    """Resolve a subprocess timeout from an env var: seconds, or None for no timeout."""
    return config.number(env_var, default, cast=float, on_nonpositive="disable")


def _resolve_convert_timeout() -> float | None:
    """Resolve the full PDF conversion timeout from PDF_CONVERT_TIMEOUT."""
    return _resolve_timeout("PDF_CONVERT_TIMEOUT", _DEFAULT_PDF_CONVERT_TIMEOUT)


def _resolve_fast_convert_timeout() -> float | None:
    """Resolve the fast-extraction timeout from PDF_FAST_CONVERT_TIMEOUT."""
    return _resolve_timeout("PDF_FAST_CONVERT_TIMEOUT", _DEFAULT_FAST_CONVERT_TIMEOUT)


class ConverterTemplateError(ValueError):
    """A PDF_CONVERTER / PDF_FAST_CONVERTER template could not be filled in.

    Every way ``str.format`` can fail on operator text becomes this one named
    error — an open set, so don't re-narrow the ``except`` to the few you can
    name. Invariant: both builders stay inside their caller's ``try``, which is
    what holds the ``{error, retryable: False}`` contract.
    """


def _format_template(template: str, env_var: str, **values: str) -> str:
    """Fill in a converter command template, or raise ConverterTemplateError."""
    try:
        return template.format(**values)
    except Exception as e:
        placeholders = ", ".join(f"{{{k}}}" for k in values)
        raise ConverterTemplateError(
            f"{env_var} is not a usable command template ({e!r}). "
            f"Use bare placeholders — {placeholders} — and balance every brace; "
            "literal braces must be doubled ({{ and }})."
        ) from e


def _setup_error(detail: object) -> str:
    """The message for a full conversion that never reached the converter."""
    return (
        f"Could not start PDF converter subprocess: {detail}. "
        "Check that bash is on PATH and that the PDF_CONVERTER / "
        "PDF_CONVERTER_VENV env vars point at a usable command."
    )


def _build_converter_command(pdf_path: Path, output_dir: Path) -> str:
    """Build the shell command for PDF-to-markdown conversion.

    ``PDF_CONVERTER`` is a named backend (``_CONVERTERS``) or a custom template;
    ``PDF_CONVERTER_VENV`` optionally names a virtualenv to activate first. ``{python}``
    is this server's interpreter, so a converter installed beside it needs no venv.
    """
    converter = config.get("PDF_CONVERTER") or "mineru"

    template = _CONVERTERS.get(converter, converter)
    cmd = _format_template(
        template,
        "PDF_CONVERTER",
        input=shlex.quote(str(pdf_path)),
        output_dir=shlex.quote(str(output_dir)),
        python=shlex.quote(sys.executable),
    )

    venv = config.get("PDF_CONVERTER_VENV")
    if venv:
        activate = Path(venv).expanduser() / "bin" / "activate"
        cmd = f"source {shlex.quote(str(activate))} && {cmd}"

    return cmd


def _build_fast_converter_command(pdf_path: Path) -> str:
    """Build the shell command for lightweight ("fast") text extraction.

    ``PDF_FAST_CONVERTER`` is a named backend (``_FAST_CONVERTERS``, default
    ``pdftotext``) or a custom template. Either **must** emit the document to
    stdout, diagnostics to stderr, and exit non-zero on failure.
    """
    converter = config.get("PDF_FAST_CONVERTER") or "pdftotext"
    template = _FAST_CONVERTERS.get(converter, converter)
    return _format_template(
        template,
        "PDF_FAST_CONVERTER",
        input=shlex.quote(str(pdf_path)),
        python=shlex.quote(sys.executable),
    )


async def _kill_process_group(proc: "asyncio.subprocess.Process") -> None:
    """SIGKILL a converter's whole process group and reap it, best-effort.

    The group, not ``proc``: killing the wrapper alone orphans a MinerU run that
    keeps eating CPU/GPU. Guarded on ``returncode`` because signalling an
    already-reaped pid can in principle reach a recycled group.
    """
    if proc.returncode is not None:
        return
    with contextlib.suppress(OSError):
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with contextlib.suppress(TimeoutError, ProcessLookupError):
        await asyncio.wait_for(proc.wait(), timeout=5.0)


class _Completed(NamedTuple):
    """A converter that ran to completion, however it exited."""

    stdout: bytes
    stderr: bytes
    returncode: int


class _SpawnFailed(NamedTuple):
    """The subprocess never started: bash missing, fork EAGAIN, permissions."""

    error: OSError


class _TimedOut(NamedTuple):
    """The converter overran its budget and its process group was killed."""

    timeout: float


_RunOutcome = _Completed | _SpawnFailed | _TimedOut


async def _run_command(cmd: str, timeout_seconds: float | None) -> _RunOutcome:
    """Run a converter under ``bash -c`` and capture both streams.

    The one subprocess driver, so cancellation and timeout discipline cannot diverge
    between the modes; each mode still words its own outcomes.
    ``start_new_session=True`` so a kill reaches the whole tree, not just the wrapping
    ``bash``. Separate pipes, never ``2>&1``: fast mode captures stdout as the document,
    full mode appends stderr last. Cancellation kills the tree here and re-raises —
    neither caller's ``finally`` signals the child.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-c",
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        return _SpawnFailed(e)

    try:
        if timeout_seconds is None:
            stdout, stderr = await proc.communicate()
        else:
            # Nested so the timeout stays a ``float`` in the handler that
            # reports it — there is no TimeoutError without a wait_for.
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            except TimeoutError:
                await _kill_process_group(proc)
                return _TimedOut(timeout_seconds)
    except asyncio.CancelledError:
        await _kill_process_group(proc)
        raise

    # ``returncode`` is ``int | None``; after communicate() it is set, and a
    # default beats an assertion that could fire in production.
    return _Completed(stdout or b"", stderr or b"", proc.returncode or 0)


def _decode(raw: bytes) -> str:
    """Decode converter output; a crashing converter can emit binary noise."""
    return raw.decode("utf-8", errors="replace")


def _shallowest_first(extract_dir: Path, pattern: str) -> list[Path]:
    """Glob converter output shallowest-first, then by path.

    MinerU emits several ``.md`` files per run and glob order is
    filesystem-dependent, so both candidate passes share this one ordering.
    """
    return sorted(
        extract_dir.glob(pattern),
        key=lambda q: (len(q.relative_to(extract_dir).parts), str(q)),
    )


def _make_extraction_dir(canonical: str) -> Path:
    """Create a fresh, private temp dir for converter output.

    ``mkdtemp`` rather than a predictable ``/tmp/pdf-convert-<canonical>``, which
    invites a symlink attack and collides across instances. The caller removes it in
    a ``finally``.
    """
    return Path(tempfile.mkdtemp(prefix=f"pdf-convert-{safe_stem(canonical)}-"))


# ``![caption](path)``, one level of nesting each side; both halves are load-bearing
# against real converter output. Flat ``\([^)]*\)`` stops at the first ``)`` in the path
# (``![cap](fig(1).png)`` leaves ``.png)`` as body text); flat ``\[([^\]]*)\]`` skips
# ``![a [b] c](path)``, leaving a dead path in agent-visible markdown.
_IMAGE_LINK_RE = re.compile(r"!\[((?:[^\[\]]|\[[^\[\]]*\])*)\]\((?:[^()]|\([^()]*\))*\)")


def _cached_response(md_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Shape a ``reparse_sections_locked`` payload as a conversion response.

    Invariant: the same keys :func:`store_markdown_and_index` returns, so an agent never
    feature-detects between a cached and a fresh conversion. ``conversion_mode`` is
    ``.get``: an entry predating the field answers ``null``, and nobody may guess for it.
    """
    return {
        "markdown_path": str(md_path),
        "sections": payload["sections"],
        "sections_detected": payload["sections_detected"],
        "cached": True,
        "conversion_mode": payload.get("conversion_mode"),
    }


def _finalize_markdown(
    namespace: str,
    canonical: str,
    md_path: Path,
    raw_markdown: str,
    mode: str,
    pdf_size_mb: float | None = None,
) -> dict[str, Any]:
    """Post-process converter output, then store it via the shared writer.

    The shared tail of both modes. Post-processing lives here, not in
    :func:`store_markdown_and_index`, because an imported markdown file is the operator's
    own text and rewriting its image links would be data loss.

    ``pdf_size_mb`` is carried only so a write the cache refuses still satisfies
    :func:`convert_pdf`'s error invariant; the markup and import paths have no PDF
    to size and pass nothing.
    """
    markdown = "\n".join(line.rstrip() for line in raw_markdown.split("\n"))

    # Image paths point into the extraction dir, deleted on return; the caption is kept.
    markdown = _IMAGE_LINK_RE.sub(r"![\1]()", markdown)

    stored = store_markdown_and_index(namespace, canonical, md_path, markdown, mode)
    if "error" in stored and pdf_size_mb is not None:
        stored["pdf_size_mb"] = round(pdf_size_mb, 1)
    return stored


async def _clear_cached(namespace: str, canonical: str) -> None:
    """Drop this paper's markdown and section index so a converter re-runs.

    Both halves under one lock, so a reader can't catch a half-cleared state:
    markdown gone, sections entry still on the old checksum.
    """
    async with sections_lock(namespace, canonical):
        drop_derived(namespace, canonical)


async def _cached_response_or_none(
    namespace: str, canonical: str, md_path: Path
) -> dict[str, Any] | None:
    """The cached conversion response, or ``None`` to convert.

    Shared by every converter: cached markdown never re-runs one, and a missing or
    stale sections entry only costs a re-parse. ``None`` also covers the file
    vanishing under the lock.
    """
    if not md_path.exists():
        return None
    async with sections_lock(namespace, canonical):
        payload = await reparse_sections_locked(namespace, canonical, md_path)
    return _cached_response(md_path, payload) if payload is not None else None


# A PDF conversion backend, by the provenance it is stored under.
ConversionMode = Literal["full", "fast"]

# A provider's own markup, by the provenance it is stored under.
MarkupMode = Literal["html", "jats"]
_RENDERERS: dict[str, Callable[[str], str]] = {
    "html": latexml.to_markdown,
    "jats": jats.to_markdown,
}


async def convert_markup(
    namespace: str,
    canonical: str,
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    *,
    mode: MarkupMode,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Markdown from a provider's own markup, cached as ``conversion_mode: mode``.

    ``mode`` picks the renderer (:mod:`.latexml` or :mod:`.jats`). ``fetch`` returns
    ``{"markup": text}`` or an error dict, keeping provider imports out. Returns the
    conversion response; a transient fetch error tagged with ``mode``; or ``None`` when
    there is no usable rendering, so the caller falls back to the PDF.

    ``force_refresh`` drops the cached markdown only after a successful render, so a
    failed fetch keeps it.
    """
    md_path = markdown_path(namespace, canonical)
    if not force_refresh and (
        cached := await _cached_response_or_none(namespace, canonical, md_path)
    ):
        return cached

    result = await fetch()
    if "error" in result:
        return None if result.get("not_found") is True else {**result, "conversion_mode": mode}

    try:
        markdown = await asyncio.to_thread(_RENDERERS[mode], result["markup"])
    except RecursionError:
        # Nesting deeper than the renderer's stack: unusable, not a reason to fail.
        return None
    if not markdown.strip():
        return None

    async with sections_lock(namespace, canonical):
        if force_refresh:
            drop_derived(namespace, canonical)
        # A racing caller may have written the markdown since the outer check.
        elif (payload := await reparse_sections_locked(namespace, canonical, md_path)) is not None:
            return _cached_response(md_path, payload)
        return await asyncio.to_thread(
            _finalize_markdown, namespace, canonical, md_path, markdown, mode
        )


def _failed_meta(mode: ConversionMode, pdf_size_mb: float) -> dict[str, Any]:
    """Common failure metadata attached to every post-stat conversion error."""
    return {
        "retryable": False,
        "conversion_mode": mode,
        "pdf_size_mb": round(pdf_size_mb, 1),
    }


def _timeout_error(
    label: str,
    env_var: str,
    timeout: float,
    pdf_size_mb: float,
    failed: dict[str, Any],
) -> dict[str, Any]:
    """Build a structured timeout error dict preserving the caller's mode wording."""
    return {
        "error": (
            f"{label} timed out after {timeout:.0f}s "
            f"(PDF: {pdf_size_mb:.1f} MB). "
            f"Increase {env_var} or set it to 'none' to disable."
        ),
        "timed_out": True,
        "timeout_seconds": timeout,
        **failed,
    }


async def _convert_fast(
    pdf_path: Path,
    namespace: str,
    canonical: str,
    md_path: Path,
    pdf_size_mb: float,
) -> dict[str, Any]:
    """Lightweight text extraction, run *outside* the global conversion lock.

    Cheap and not GPU-bound, so it never queues behind a heavy conversion and
    can never return ``busy``. Its only serialisation is the per-paper sections
    lock, which keeps two callers on one paper from both spawning.
    """
    async with sections_lock(namespace, canonical):
        # A racing caller may have written the markdown since the outer check. The
        # shared re-parser, not a third entry assembled here, is what keeps
        # ``conversion_mode`` honest; None means the file is gone — extract.
        cached = await reparse_sections_locked(namespace, canonical, md_path)
        if cached is not None:
            return _cached_response(md_path, cached)

        failed = _failed_meta("fast", pdf_size_mb)

        try:
            cmd = _build_fast_converter_command(pdf_path)
        except ConverterTemplateError as e:
            # Invariant: the builder stays inside this try — a malformed
            # PDF_FAST_CONVERTER is {error, retryable: False}, never a raise.
            return {"error": str(e), **failed}
        outcome = await _run_command(cmd, _resolve_fast_convert_timeout())

        if isinstance(outcome, _SpawnFailed):
            return {
                "error": (
                    f"Could not start fast PDF extractor subprocess: {outcome.error}. "
                    "Check that the PDF_FAST_CONVERTER command is installed "
                    "(default 'pdftotext' needs poppler-utils; 'pymupdf' needs "
                    "`pip install academic-tools-mcp[fast]`)."
                ),
                **failed,
            }

        if isinstance(outcome, _TimedOut):
            return _timeout_error(
                "Fast PDF extraction",
                "PDF_FAST_CONVERT_TIMEOUT",
                outcome.timeout,
                pdf_size_mb,
                failed,
            )

        if outcome.returncode != 0:
            # stderr has the diagnostics; stdout is the document channel, empty on failure.
            output = _decode(outcome.stderr) or _decode(outcome.stdout)
            return {
                "error": (
                    f"Fast PDF extraction failed (exit {outcome.returncode}): {output[-500:]}"
                ),
                **failed,
            }

        markdown = _decode(outcome.stdout)
        # Form feed is pdftotext's page break; a no-op for a backend that emits none.
        markdown = markdown.replace("\f", "\n")
        if not markdown.strip():
            return {
                "error": (
                    f"Fast PDF extractor produced no text (PDF: {pdf_size_mb:.1f} MB). "
                    "The PDF may be image-only/scanned — try full conversion (MinerU "
                    "runs OCR) instead."
                ),
                **failed,
            }

        return await asyncio.to_thread(
            _finalize_markdown, namespace, canonical, md_path, markdown, "fast", pdf_size_mb
        )


async def _convert_full(
    pdf_path: Path,
    namespace: str,
    canonical: str,
    md_path: Path,
    pdf_size_mb: float,
) -> dict[str, Any]:
    """Heavy PDF-to-markdown conversion, run under the global single-conversion gate."""
    # Check-then-acquire is safe: acquiring an uncontended asyncio.Lock returns
    # without yielding, so nothing can slip between these two statements.
    if _global_convert_lock.locked():
        return _busy_error(pdf_size_mb)

    async with _global_convert_lock:
        global _current_conversion  # noqa: PLW0603 — the gate is process-wide by design
        _current_conversion = {
            "namespace": namespace,
            "canonical": canonical,
            "started_at": time.monotonic(),
        }
        # Bound before the try: the finally reads it even if the first statement raises.
        extract_dir: Path | None = None
        try:
            failed = _failed_meta("full", pdf_size_mb)

            try:
                extract_dir = _make_extraction_dir(canonical)
                converter_cmd = _build_converter_command(pdf_path, extract_dir)
            except (OSError, ConverterTemplateError) as e:
                # A bad template or an unwritable temp dir — not a converter that failed.
                return {"error": _setup_error(e), **failed}

            outcome = await _run_command(converter_cmd, _resolve_convert_timeout())

            if isinstance(outcome, _SpawnFailed):
                return {"error": _setup_error(outcome.error), **failed}

            if isinstance(outcome, _TimedOut):
                return _timeout_error(
                    "PDF conversion", "PDF_CONVERT_TIMEOUT", outcome.timeout, pdf_size_mb, failed
                )

            if outcome.returncode != 0:
                # Invariant: stderr last, so a chatty stdout can't push the real
                # error out of the truncated tail.
                output = _decode(outcome.stdout) + _decode(outcome.stderr)
                return {
                    "error": f"PDF conversion failed (exit {outcome.returncode}): {output[-500:]}",
                    **failed,
                }

            # Prefer a file named after the PDF, else any .md.
            stem = pdf_path.stem
            candidates = _shallowest_first(extract_dir, f"**/{stem}.md") or _shallowest_first(
                extract_dir, "**/*.md"
            )

            if not candidates:
                return {
                    "error": f"PDF converter produced no markdown output (PDF: {pdf_size_mb:.1f} MB).",
                    **failed,
                }

            source_md = candidates[0]

            # One worker hop for read + rewrite + write + parse: a thesis is
            # megabytes of regex and hashing, and the loop is serving other calls.
            def _read_and_finalize() -> dict[str, Any]:
                raw = source_md.read_text(encoding="utf-8")
                return _finalize_markdown(namespace, canonical, md_path, raw, "full", pdf_size_mb)

            return await asyncio.to_thread(_read_and_finalize)
        finally:
            # Every exit path, so a failed conversion can't leak a /tmp dir.
            if extract_dir is not None:
                shutil.rmtree(extract_dir, ignore_errors=True)
            _current_conversion = None


async def convert_pdf(
    pdf_path: Path,
    namespace: str,
    canonical: str,
    *,
    force_refresh: bool = False,
    mode: ConversionMode = "full",
) -> dict[str, Any]:
    """Convert a PDF to markdown, cache the result, and return section index.

    Args:
        pdf_path: Path to the cached PDF file.
        namespace: Cache namespace (e.g., "arxiv").
        canonical: Canonical ID for cache keying.
        force_refresh: Drop cached markdown + section index so the converter re-runs.
            Use after replacing the source PDF or upgrading the converter.
        mode: ``"full"`` (default) or ``"fast"`` — see the module docstring.

    Returns:
        Dict with markdown_path, sections, sections_detected, cached, conversion_mode.
        On failure ``{error, retryable}``, plus ``conversion_mode`` (the mode that
        *failed*) and ``pdf_size_mb`` once the PDF has been sized.
    """
    if mode not in ("full", "fast"):
        # The MCP boundary types this Literal, so only a direct library caller
        # gets here — and a typo must not silently start a 20-minute run.
        return {
            "error": f"Unknown conversion mode {mode!r}. Use 'full' or 'fast'.",
            "retryable": False,
        }

    md_path = markdown_path(namespace, canonical)

    if force_refresh:
        await _clear_cached(namespace, canonical)
    elif (cached := await _cached_response_or_none(namespace, canonical, md_path)) is not None:
        return cached

    # One stat, no exists(): a concurrent unlink fits through that window and the answer
    # is the same either way. The error stays unnamed — no cache path crosses the MCP
    # boundary, and _strip_internal_paths only drops path-valued *keys*.
    try:
        pdf_size_bytes = pdf_path.stat().st_size
    except OSError:
        return {"error": "PDF not found in the cache.", "retryable": False}

    # Reported on every error from here down, so callers can gauge feasibility.
    pdf_size_mb = pdf_size_bytes / (1024 * 1024)

    if mode == "fast":
        return await _convert_fast(pdf_path, namespace, canonical, md_path, pdf_size_mb)
    return await _convert_full(pdf_path, namespace, canonical, md_path, pdf_size_mb)
