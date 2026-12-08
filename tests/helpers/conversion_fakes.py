"""Shared fixtures and subprocess stand-ins for the conversion tests.

Sibling of ``download_fakes``. The conversion suites split along the same
seams the package does, and all of them need a cache root, a PDF that exists,
a way to pin ``config.get``, and a process that never really ran.
"""

import contextlib
import errno
import locale
from pathlib import Path
from unittest.mock import patch

import pytest

from academic_tools_mcp import papers
from academic_tools_mcp.store import atomic, cache, stems


def simulate_full_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``atomic.write_text`` raise ``ENOSPC`` for the current test."""

    def enospc(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic, "write_text", enospc)


@contextlib.contextmanager
def c_ctype_locale():
    """Pin LC_CTYPE to C for the body so an encoding-less read() picks ASCII
    — the situation in an LC_ALL=C container/cron job. Restored on exit."""
    saved = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "C")
    except locale.Error:
        pytest.skip("C locale not available on this host")
    try:
        yield
    finally:
        locale.setlocale(locale.LC_CTYPE, saved)


def seed_markdown(namespace: str, canonical: str, body: str) -> Path:
    """Write markdown straight into the cache path (no subprocess)."""
    md_path = stems.markdown_path(namespace, canonical)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(body, encoding="utf-8")
    return md_path


def seed_index(namespace: str, canonical: str, markdown: str, mode: str | None) -> Path:
    """Seed markdown plus a matching, non-stale section index."""
    md_path = seed_markdown(namespace, canonical, markdown)
    sections, detected = papers.sections.parse_sections_and_detect(markdown)
    cache.put(
        namespace,
        "sections",
        stems.sections_key(canonical),
        {
            "sections": sections,
            "sections_detected": detected,
            "markdown_checksum": stems.checksum_text(markdown),
            "conversion_mode": mode,
        },
    )
    return md_path


def env(**overrides):
    """Patch ``config.get`` to return only these settings."""
    return patch("academic_tools_mcp.papers.convert.config.get", side_effect=overrides.get)


def fake_proc(*, returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"", pid: int = 909090):
    """A stand-in for ``asyncio.subprocess.Process`` that never really ran."""

    class FakeProc:
        def __init__(self):
            self.pid = pid
            self.returncode = returncode

        async def communicate(self):
            return stdout, stderr

        async def wait(self):
            self.returncode = -9
            return -9

    return FakeProc


def spawning(proc_cls):
    """A ``create_subprocess_exec`` replacement yielding ``proc_cls``."""

    async def _spawn(*args, **kwargs):
        return proc_cls()

    return _spawn


def hanging_proc(*, pid: int = 424242, wait_delay: float = 0.0):
    """A subprocess stand-in whose ``communicate()`` hangs until cancelled/timed out."""
    import asyncio

    class HangingProc:
        def __init__(self):
            self.pid = pid
            self.returncode = None
            self.waited = False

        async def communicate(self):
            await asyncio.Future()

        async def wait(self):
            if wait_delay:
                await asyncio.sleep(wait_delay)
            self.waited = True
            self.returncode = -9
            return -9

    return HangingProc
