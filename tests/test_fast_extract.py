"""``fast_extract`` — the bundled pymupdf runner for ``mode="fast"``.

This module was at 0% coverage: the only test mentioning it asserted on the
*command string* built for it, never running it. Its whole job is to behave
correctly when things go wrong (pymupdf absent, PDF corrupt, wrong argv), so
none of that was exercised.
"""

import subprocess
import sys

import pytest

from academic_tools_mcp import fast_extract


class TestArgvHandling:
    @pytest.mark.parametrize("argv", [[], ["prog"], ["prog", "a", "b"]])
    def test_wrong_arity_exits_2_with_usage(self, argv, capsys):
        assert fast_extract.main(argv) == 2
        assert "usage:" in capsys.readouterr().err

    def test_usage_goes_to_stderr_not_stdout(self, capsys):
        # stdout is the extracted-text channel; anything else there would be
        # cached as if it were the paper.
        fast_extract.main(["prog"])
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err


class TestMissingDependency:
    def test_import_error_exits_1_with_actionable_message(self, monkeypatch, capsys):
        import builtins

        real_import = builtins.__import__

        def no_pymupdf(name, *args, **kwargs):
            if name == "pymupdf":
                raise ImportError("No module named 'pymupdf'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_pymupdf)

        assert fast_extract.main(["prog", "/nonexistent.pdf"]) == 1
        err = capsys.readouterr().err
        assert "pymupdf is unusable" in err
        # The reason is carried: a broken native install also raises ImportError.
        assert "No module named 'pymupdf'" in err
        assert "academic-tools-mcp[fast]" in err
        assert "PDF_FAST_CONVERTER" in err

    def test_nothing_is_written_to_stdout_on_failure(self, monkeypatch, capsys):
        import builtins

        real_import = builtins.__import__

        def no_pymupdf(name, *args, **kwargs):
            if name == "pymupdf":
                raise ImportError("nope")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_pymupdf)
        fast_extract.main(["prog", "/nonexistent.pdf"])
        # A non-zero exit with empty markdown must not be cached as a paper.
        assert capsys.readouterr().out == ""


try:
    import pymupdf
except ImportError:  # pragma: no cover - depends on whether [fast] is installed
    pymupdf = None

# Only the extraction tests need the optional dependency; argv handling and the
# missing-dependency path must run everywhere, which a module-level
# importorskip would have prevented.
requires_pymupdf = pytest.mark.skipif(
    pymupdf is None, reason="needs the optional [fast] extra (pip install academic-tools-mcp[fast])"
)


@requires_pymupdf
class TestExtraction:
    def test_corrupt_pdf_exits_1_with_a_clear_message(self, tmp_path, capsys):
        bad = tmp_path / "corrupt.pdf"
        bad.write_bytes(b"not a pdf at all")

        assert fast_extract.main(["prog", str(bad)]) == 1
        assert "failed to extract text" in capsys.readouterr().err

    def test_missing_file_exits_1(self, tmp_path, capsys):
        assert fast_extract.main(["prog", str(tmp_path / "absent.pdf")]) == 1
        assert capsys.readouterr().err

    def test_real_pdf_text_goes_to_stdout(self, tmp_path, capsys):
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Hello from a real PDF")
        pdf = tmp_path / "ok.pdf"
        doc.save(str(pdf))
        doc.close()

        assert fast_extract.main(["prog", str(pdf)]) == 0
        assert "Hello from a real PDF" in capsys.readouterr().out

    def test_runs_as_a_module_end_to_end(self, tmp_path):
        # The contract papers.convert._convert_fast relies on: `python -m ... <pdf>`
        # emits text on stdout and exits 0. Nothing tested this for real.
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "Module entry point works")
        pdf = tmp_path / "m.pdf"
        doc.save(str(pdf))
        doc.close()

        proc = subprocess.run(
            [sys.executable, "-m", "academic_tools_mcp.fast_extract", str(pdf)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "Module entry point works" in proc.stdout

    def test_non_ascii_text_survives_the_stdout_round_trip(self, tmp_path):
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 72), "Schrödinger café résumé")
        pdf = tmp_path / "u.pdf"
        doc.save(str(pdf))
        doc.close()

        proc = subprocess.run(
            [sys.executable, "-m", "academic_tools_mcp.fast_extract", str(pdf)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "Schrödinger" in proc.stdout
        assert "café" in proc.stdout

    def test_mupdf_font_error_does_not_pollute_stdout(self, tmp_path):
        broken_font_pdf = (
            b"%PDF-1.4\n"
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >> endobj\n"
            b"4 0 obj << /Type /Font /Subtype /TrueType /BaseFont /BrokenFont /FontDescriptor 5 0 R >> endobj\n"
            b"5 0 obj << /Type /FontDescriptor /FontName /BrokenFont /Flags 32 /FontBBox [0 0 1000 1000] /ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 /FontFile2 7 0 R >> endobj\n"
            b"6 0 obj << /Length 48 >> stream\nBT /F1 12 Tf 72 720 Td (Hello broken font) Tj ET\nendstream endobj\n"
            b"7 0 obj << /Length 16 >> stream\nNOT_A_VALID_FONT\nendstream endobj\n"
            b"trailer << /Root 1 0 R >>\n%%EOF\n"
        )
        pdf = tmp_path / "broken_font.pdf"
        pdf.write_bytes(broken_font_pdf)

        proc = subprocess.run(
            [sys.executable, "-m", "academic_tools_mcp.fast_extract", str(pdf)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "Hello broken font" in proc.stdout
        assert "MuPDF error" not in proc.stdout
