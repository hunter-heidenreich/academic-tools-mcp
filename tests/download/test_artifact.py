"""Tests for `download/artifact.py` — is the file on disk a usable PDF."""

from __future__ import annotations

from pathlib import Path

import pytest

from academic_tools_mcp.download import artifact


class TestIsUsablePdf:
    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (b"", False),
            (b"<!DOCTYPE html><html>Paywall</html>", False),
            (b"<html><head><title>Paywall</title></head></html>", False),
            (b"x" * 4096 + b"%PDF-1.7", False),
            (b"%PDF-1.4\n...", True),
            # `%PDF-` is scanned in a prefix, not demanded at byte 0.
            (b"\xef\xbb\xbf\n  %PDF-1.7\nbody", True),
        ],
    )
    def test_content_sniffing(self, tmp_path, content, expected):
        p = tmp_path / "sample.pdf"
        p.write_bytes(content)
        assert artifact.is_usable_pdf(p) is expected

    def test_missing_file_and_directory_are_not_usable(self, tmp_path):
        assert artifact.is_usable_pdf(tmp_path / "nope.pdf") is False
        d = tmp_path / "adir.pdf"
        d.mkdir()
        assert artifact.is_usable_pdf(d) is False


class TestCachedHit:
    def test_returns_none_for_zero_byte(self, tmp_path):
        p = tmp_path / "empty.pdf"
        p.write_bytes(b"")
        assert artifact.cached_hit(p) is None

    def test_returns_payload_for_real_pdf(self, tmp_path):
        p = tmp_path / "real.pdf"
        p.write_bytes(b"%PDF-1.4\nxyz")
        hit = artifact.cached_hit(p)
        assert hit == {"path": str(p), "size_bytes": 12, "cached": True}

    def test_an_oserror_on_stat_or_open_is_a_miss(self, tmp_path, monkeypatch):
        """A file that vanishes between stat and open must return None, not OSError."""
        p = tmp_path / "real.pdf"
        p.write_bytes(b"%PDF-1.4\nxyz")

        def vanishing_open(self, *args, **kwargs):
            if self == p:
                raise OSError("file vanished")
            raise AssertionError(f"unexpected open of {self}")

        monkeypatch.setattr(Path, "open", vanishing_open)
        assert artifact.cached_hit(p) is None
