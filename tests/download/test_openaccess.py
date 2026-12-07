"""Tests for the gated open-access PDF download path.

`download_pdf(identifier, allow_oa_url=True)` fetches a generic publisher
DOI from the open-access PDF URL OpenAlex reports for it — never an
arbitrary URL. Covers the URL-extraction helper, the OA download function,
the `%PDF-` / Content-Type content guard in `stream_to_file`, and the
server-level dispatch gating.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

import httpx
import pytest

from academic_tools_mcp import manual
from academic_tools_mcp.download import openaccess, streaming
from academic_tools_mcp.net import clients
from academic_tools_mcp.providers import acl, arxiv, biorxiv, openalex
from academic_tools_mcp.store import cache, stems
from academic_tools_mcp.tools import formatting, pipeline
from tests.helpers.download_fakes import (
    TIMEOUT as _TIMEOUT,
    install_stream as _install_stream,
    mock_stream_response as _mock_stream_response,
    passthrough_slot as _passthrough_slot,
    streaming_client as _streaming_client,
)

_DOI = "10.1162/tacl_a_00001"


# --- shared mock plumbing --------------------------------------------------


def _oa_dest() -> Path:
    return Path(manual.resolve_target(_DOI)["pdf_path"])


def _stub_get_work(monkeypatch, work: dict) -> None:
    async def fake_get_work(dois, **_kw):
        return work

    monkeypatch.setattr(openalex, "get_work", fake_get_work)


# --- best_pdf_url ----------------------------------------------------------


class TestBestPdfUrl:
    def test_prefers_best_oa_location(self):
        work = {
            "best_oa_location": {"pdf_url": "http://x/best.pdf"},
            "primary_location": {"pdf_url": "http://x/primary.pdf"},
            "open_access": {"oa_url": "http://x/landing"},
        }
        assert openalex.best_pdf_url(work) == "http://x/best.pdf"

    def test_falls_back_to_primary_location(self):
        work = {
            "best_oa_location": {"pdf_url": None},
            "primary_location": {"pdf_url": "http://x/primary.pdf"},
            "open_access": {"oa_url": "http://x/landing"},
        }
        assert openalex.best_pdf_url(work) == "http://x/primary.pdf"

    def test_falls_back_to_oa_url(self):
        work = {
            "best_oa_location": {"pdf_url": None},
            "primary_location": {},
            "open_access": {"oa_url": "http://x/landing"},
        }
        assert openalex.best_pdf_url(work) == "http://x/landing"

    def test_returns_none_when_all_absent(self):
        assert openalex.best_pdf_url({"open_access": {"oa_url": None}}) is None

    def test_tolerates_explicit_null_subobjects(self):
        # OpenAlex returns these keys as explicit null for closed-access works.
        work = {
            "best_oa_location": None,
            "primary_location": None,
            "open_access": None,
        }
        assert openalex.best_pdf_url(work) is None

    @pytest.mark.parametrize("wrong", ["a string", ["a", "list"], 42, True])
    def test_a_wrong_shaped_subobject_is_skipped_not_a_crash(self, wrong):
        """These arrive from untyped JSON. A non-dict reaches ``.get`` as an
        ``AttributeError``, and nothing between here and the MCP tool catches
        one — ``streaming.cached_download`` does not wrap its ``fetch``."""
        work = {
            "best_oa_location": wrong,
            "primary_location": wrong,
            "open_access": {"oa_url": "http://x/landing"},
        }
        assert openalex.best_pdf_url(work) == "http://x/landing"
        assert openalex.best_pdf_url({"best_oa_location": wrong}) is None

    @pytest.mark.parametrize("wrong", [42, ["http://x/a.pdf"], {"href": "http://x/a.pdf"}, ""])
    def test_a_non_string_url_is_never_returned(self, wrong):
        """Whatever this returns is fetched, so a non-string would reach httpx
        unvalidated — the trust boundary is a URL *string* or nothing."""
        work = {
            "best_oa_location": {"pdf_url": wrong},
            "primary_location": {"pdf_url": wrong},
            "open_access": {"oa_url": wrong},
        }
        assert openalex.best_pdf_url(work) is None

    @pytest.mark.parametrize(
        "unusable",
        [
            "   ",
            "/relative/path.pdf",
            "example.org/paper.pdf",
            "ftp://ftp.example.org/paper.pdf",
            "file:///etc/passwd",
            "https:///hostless.pdf",
            "http://:80/empty-host.pdf",
            "http://[::1/unclosed-ipv6.pdf",
            "http://example.org:bad/bad-port.pdf",
            "http://localhost/local.pdf",
            "http://127.0.0.1/loopback.pdf",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/private.pdf",
            "http://192.168.1.1/private.pdf",
            "http://[::1]/ipv6-loopback.pdf",
            "http://[::ffff:127.0.0.1]/mapped-loopback.pdf",
            "http://user:secret@example.org/cred.pdf",
        ],
    )
    def test_an_unusable_url_falls_through_to_the_next_candidate(self, unusable):
        """A non-HTTP, hostless or malformed URL in ``best_oa_location`` must not
        shadow a valid ``https://`` fallback in ``primary_location`` or
        ``open_access`` — and if all three are unusable, ``None`` is returned."""
        with_fallback = {
            "best_oa_location": {"pdf_url": unusable},
            "primary_location": {"pdf_url": "https://x/primary.pdf"},
            "open_access": {"oa_url": "https://x/landing"},
        }
        assert openalex.best_pdf_url(with_fallback) == "https://x/primary.pdf"

        all_unusable = {
            "best_oa_location": {"pdf_url": unusable},
            "primary_location": {"pdf_url": unusable},
            "open_access": {"oa_url": unusable},
        }
        assert openalex.best_pdf_url(all_unusable) is None

    def test_surrounding_whitespace_is_stripped_on_a_valid_url(self):
        work = {"best_oa_location": {"pdf_url": "  https://x/best.pdf\n"}}
        assert openalex.best_pdf_url(work) == "https://x/best.pdf"


# --- metadata surfaces pdf_url ---------------------------------------------


class TestMetadataPdfUrl:
    def test_format_openalex_metadata_includes_pdf_url(self):
        work = {
            "title": "T",
            "doi": "https://doi.org/" + _DOI,
            "best_oa_location": {"pdf_url": "http://x/best.pdf"},
            "open_access": {"is_oa": True, "oa_status": "gold", "oa_url": "http://x/l"},
        }
        out = formatting.format_openalex_metadata(work, _DOI)
        assert out["pdf_url"] == "http://x/best.pdf"
        assert out["oa_url"] == "http://x/l"  # existing field preserved

    def test_pdf_url_none_for_closed_access(self):
        work = {"title": "T", "open_access": {"is_oa": False}}
        assert formatting.format_openalex_metadata(work, _DOI)["pdf_url"] is None


# --- openaccess.download_pdf ----------------------------------------------


class TestOaDownload:
    @pytest.mark.asyncio
    async def test_success_writes_pdf_to_manual_namespace(self, monkeypatch):
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        fresh = [b"%PDF-1.4 ", b"OA ", b"BODY"]
        _install_stream(monkeypatch, _mock_stream_response(chunks=fresh))

        result = await openaccess.download_pdf(_DOI)

        dest = _oa_dest()
        assert result["cached"] is False
        assert dest.exists()
        assert dest.read_bytes() == b"".join(fresh)

    @pytest.mark.asyncio
    async def test_cache_hit_skips_network(self, monkeypatch):
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 cached")

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("network hit on cache hit")

        monkeypatch.setattr(openalex, "get_work", boom)

        result = await openaccess.download_pdf(_DOI)
        assert result["cached"] is True
        assert result["size_bytes"] == len(b"%PDF-1.4 cached")

    @pytest.mark.asyncio
    async def test_no_oa_url_returns_error(self, monkeypatch):
        _stub_get_work(
            monkeypatch,
            {"open_access": {"is_oa": False, "oa_status": "closed"}},
        )
        result = await openaccess.download_pdf(_DOI)
        assert "error" in result
        assert "no open-access pdf url" in result["error"].lower()
        assert "import_paper" in result["suggestion"]
        # Closed-access is a definitive, non-retryable condition for this paper.
        assert result["retryable"] is False
        assert not _oa_dest().exists()

    @pytest.mark.asyncio
    async def test_malformed_open_access_field_degrades_gracefully(self, monkeypatch):
        _stub_get_work(monkeypatch, {"open_access": "closed"})
        result = await openaccess.download_pdf(_DOI)
        assert "error" in result
        assert "oa_status=None" in result["error"]
        assert result["retryable"] is False
        assert not _oa_dest().exists()

    @pytest.mark.asyncio
    async def test_not_in_openalex_propagates_error(self, monkeypatch):
        # Mirrors openalex.get_work's real 404 payload, not_found flag included
        # — that flag is what marks the miss definitive.
        _stub_get_work(monkeypatch, {"error": f"No work found for DOI: {_DOI}", "not_found": True})
        result = await openaccess.download_pdf(_DOI)
        # Prefixed: the agent called download_pdf, not OpenAlex.
        assert result["error"] == f"{openaccess.LABEL}: No work found for DOI: {_DOI}"
        # A definitive (non-retryable) OpenAlex miss keeps the import escape hatch.
        assert "import_paper" in result["suggestion"]
        assert not _oa_dest().exists()

    @pytest.mark.asyncio
    async def test_transient_openalex_error_has_no_import_suggestion(self, monkeypatch):
        # A retryable OpenAlex error (timeout / 5xx) is surfaced as-is: the
        # agent should retry, NOT be told to go fetch the PDF by hand.
        _stub_get_work(monkeypatch, {"error": "upstream timeout", "retryable": True})
        result = await openaccess.download_pdf(_DOI)
        assert result["error"] == f"{openaccess.LABEL}: upstream timeout"
        assert result["retryable"] is True
        assert "suggestion" not in result
        assert not _oa_dest().exists()

    @pytest.mark.asyncio
    async def test_no_oa_url_failure_is_negative_cached(self, monkeypatch):
        _stub_get_work(
            monkeypatch,
            {"open_access": {"is_oa": False, "oa_status": "closed"}},
        )
        result1 = await openaccess.download_pdf(_DOI)
        assert "error" in result1

        # Second call must be served from the negative cache — no OpenAlex hit.
        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("network hit on negative-cache hit")

        monkeypatch.setattr(openalex, "get_work", boom)
        result2 = await openaccess.download_pdf(_DOI)
        assert result2 == result1
        assert "_expires_at" not in result2

    @pytest.mark.asyncio
    async def test_landing_page_failure_is_negative_cached(self, monkeypatch):
        # OpenAlex only knows an HTML landing page (oa_url, not a pdf_url).
        # stream_to_file rejects it; the rejection must be negative-cached so
        # a retrying agent doesn't re-fetch-and-reject the page every call.
        _stub_get_work(monkeypatch, {"open_access": {"oa_url": "http://x/landing"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(
            monkeypatch,
            _mock_stream_response(chunks=[b"<html>paywall</html>"], content_type="text/html"),
        )
        result1 = await openaccess.download_pdf(_DOI)
        assert "error" in result1
        assert not _oa_dest().exists()

        # Second call: served from negative cache — neither OpenAlex nor the
        # publisher host is touched.
        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("network hit on negative-cache hit")

        monkeypatch.setattr(openalex, "get_work", boom)
        monkeypatch.setattr(clients, "get_client", boom)
        result2 = await openaccess.download_pdf(_DOI)
        assert result2 == result1
        assert "_expires_at" not in result2

    @pytest.mark.asyncio
    async def test_size_cap_failure_is_not_negative_cached(self, monkeypatch):
        # MAX_PDF_BYTES is a config knob, not a property of the paper. A
        # size-cap abort must NOT be negative-cached: raising the cap should
        # let the next call succeed without force_refresh.
        monkeypatch.setenv("MAX_PDF_BYTES", "4")
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(
            monkeypatch,
            _mock_stream_response(chunks=[b"%PDF-1.4 way over the four-byte cap"]),
        )

        calls = {"n": 0}

        async def counting_get_work(dois, **_kw):
            calls["n"] += 1
            return {"best_oa_location": {"pdf_url": "http://x/p.pdf"}}

        monkeypatch.setattr(openalex, "get_work", counting_get_work)

        result1 = await openaccess.download_pdf(_DOI)
        assert "max_bytes" in result1

        # Second call re-resolves OpenAlex rather than serving a negative hit.
        result2 = await openaccess.download_pdf(_DOI)
        assert "max_bytes" in result2
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_force_refresh_ignores_negative_cache(self, monkeypatch):
        # Seed a negative entry with a first failed (closed-access) call.
        _stub_get_work(
            monkeypatch,
            {"open_access": {"is_oa": False, "oa_status": "closed"}},
        )
        first = await openaccess.download_pdf(_DOI)
        assert "error" in first

        # force_refresh must bypass (and clear) the negative entry: a now-OA
        # paper with a valid stream succeeds instead of returning the stale miss.
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 fresh"]))
        result = await openaccess.download_pdf(_DOI, force_refresh=True)
        assert result["cached"] is False
        assert _oa_dest().read_bytes() == b"%PDF-1.4 fresh"

    @pytest.mark.asyncio
    async def test_a_transport_error_is_not_negative_cached(self, monkeypatch):
        """A timeout is not a fact about the paper. It was cached for 24h
        anyway: the predicate asked ``retryable is not True``, and
        ``http.error_dict`` sets ``retryable`` on backpressure alone — so a
        timeout, a connection error, a 5xx and a 429 all arrived with no
        ``retryable`` key and were classified permanent. The predicate is now
        an allowlist (``retryable is False``)."""
        resolves = 0

        async def counting_get_work(doi, **kwargs):
            nonlocal resolves
            resolves += 1
            return {"best_oa_location": {"pdf_url": "http://x/p.pdf"}}

        monkeypatch.setattr(openalex, "get_work", counting_get_work)
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)

        class ExplodingClient:
            def stream(self, *_args, **_kwargs):
                raise httpx.ReadTimeout("boom")

        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: ExplodingClient())

        first = await openaccess.download_pdf(_DOI)
        assert "error" in first
        assert "timed out" in first["error"]

        # The second call must re-resolve and re-attempt, not serve a cached
        # verdict that the paper has no open-access copy.
        second = await openaccess.download_pdf(_DOI)
        assert "error" in second
        assert resolves == 2, "a transient failure was negative-cached"

    @pytest.mark.asyncio
    async def test_a_definitive_failure_is_still_negative_cached(self, monkeypatch):
        """The allowlist must not swing the other way: a real "no OA copy"
        verdict still short-circuits, so a retrying agent doesn't re-resolve
        OpenAlex on every call."""
        resolves = 0

        async def counting_get_work(doi, **kwargs):
            nonlocal resolves
            resolves += 1
            return {"open_access": {"is_oa": False, "oa_status": "closed"}}

        monkeypatch.setattr(openalex, "get_work", counting_get_work)

        assert "error" in await openaccess.download_pdf(_DOI)
        assert "error" in await openaccess.download_pdf(_DOI)
        assert resolves == 1, "a definitive miss should be served from the negative cache"

    @pytest.mark.asyncio
    async def test_zero_byte_cached_file_is_a_miss(self, monkeypatch):
        # A 0-byte leftover from an interrupted write must not be served as a
        # cache hit — it's re-downloaded like the manual import path does.
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"")

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 fresh"]))

        result = await openaccess.download_pdf(_DOI)
        assert result["cached"] is False
        assert dest.read_bytes() == b"%PDF-1.4 fresh"

    @pytest.mark.asyncio
    async def test_an_unclassified_openalex_4xx_has_no_import_suggestion(self, monkeypatch):
        """Regression: an OpenAlex 403 used to be read as a definitive miss.

        ``http.error_dict`` leaves every non-retryable 4xx *unflagged* — no
        ``retryable`` key at all — so a denylist (``retryable is not True``)
        classified a 403, a 451 and the defensive fallback as dead ends and
        told the agent to go fetch the PDF by hand. The classifier is an
        allowlist: only ``not_found`` or ``retryable is False`` earns the hatch.
        """
        resolves = 0

        async def counting_get_work(dois, **_kw):
            nonlocal resolves
            resolves += 1
            return {"error": "OpenAlex HTTP 403: <html>Forbidden</html>"}

        monkeypatch.setattr(openalex, "get_work", counting_get_work)

        result = await openaccess.download_pdf(_DOI)
        assert result["error"] == f"{openaccess.LABEL}: OpenAlex HTTP 403: <html>Forbidden</html>"
        assert "suggestion" not in result, "an unknown verdict is not a dead end"

        # And it is not negative-cached, so the next call really re-resolves.
        await openaccess.download_pdf(_DOI)
        assert resolves == 2

    @pytest.mark.asyncio
    async def test_slot_is_keyed_on_the_resolved_publisher_url(self, monkeypatch):
        """The throttle is ``per_host=True``, so the argument handed to
        ``_request_slot`` is what per-host pacing keys on. Passing the DOI, the
        dest path or a constant would silently collapse every publisher onto
        one key while every other test stayed green."""
        seen = []

        @contextlib.asynccontextmanager
        async def recording_slot(url):
            seen.append(url)
            yield

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "https://pub.example/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", recording_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 x"]))

        await openaccess.download_pdf(_DOI)
        assert seen == ["https://pub.example/p.pdf"]

    @pytest.mark.asyncio
    async def test_request_slot_paces_per_publisher_host(self):
        """The real wrapper, not the passthrough every other test installs:
        `per_host=True` means the last-start map is keyed by netloc, so two
        publishers never pace each other."""
        async with openaccess._request_slot("https://a.example/one.pdf"):
            pass
        async with openaccess._request_slot("https://b.example:8443/two.pdf"):
            pass

        assert set(openaccess._throttle._last_start) == {"a.example", "b.example:8443"}

    @pytest.mark.asyncio
    async def test_force_refresh_preserves_the_cached_pdf_on_404(self, monkeypatch):
        # The OA dest lives in the shared `manual` namespace, so a destroyed
        # file may be the operator's own imported paper.
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 OLD cached bytes")

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(status_code=404))

        result = await openaccess.download_pdf(_DOI, force_refresh=True)
        assert result["retryable"] is False
        assert dest.read_bytes() == b"%PDF-1.4 OLD cached bytes"
        assert not list(dest.parent.glob("*.tmp")), "temp file leaked"

    @pytest.mark.asyncio
    async def test_force_refresh_preserves_the_cached_pdf_on_transport_error(self, monkeypatch):
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 OLD cached bytes")

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)

        class ExplodingClient:
            def stream(self, *_args, **_kwargs):
                raise httpx.ConnectError("boom")

        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: ExplodingClient())

        result = await openaccess.download_pdf(_DOI, force_refresh=True)
        assert result["retryable"] is True
        assert dest.read_bytes() == b"%PDF-1.4 OLD cached bytes"
        assert not list(dest.parent.glob("*.tmp")), "temp file leaked"

    @pytest.mark.asyncio
    async def test_force_refresh_preserves_the_cached_pdf_on_size_cap(self, monkeypatch):
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 OLD cached bytes")

        monkeypatch.setenv("MAX_PDF_BYTES", "4")
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 far too long"]))

        result = await openaccess.download_pdf(_DOI, force_refresh=True)
        assert result["max_bytes"] == 4
        assert "suggestion" not in result, "raise the cap, don't fetch it by hand"
        assert dest.read_bytes() == b"%PDF-1.4 OLD cached bytes"
        assert not list(dest.parent.glob("*.tmp")), "temp file leaked"

    @pytest.mark.asyncio
    async def test_force_refresh_restreams_over_a_usable_cached_pdf(self, monkeypatch):
        """``cached_download`` skips its in-slot re-check under force_refresh —
        without that skip a refresh is a no-op exactly when a usable PDF is
        already on disk, which is the case force_refresh exists to fix."""
        dest = _oa_dest()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"%PDF-1.4 OLD cached bytes")

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 NEW"]))

        result = await openaccess.download_pdf(_DOI, force_refresh=True)
        assert result["cached"] is False
        assert dest.read_bytes() == b"%PDF-1.4 NEW"

    @pytest.mark.asyncio
    async def test_force_refresh_clears_the_negative_entry(self, monkeypatch):
        # Not merely bypasses it: a later *plain* call must not be served the
        # stale verdict the refresh already disproved.
        _stub_get_work(monkeypatch, {"open_access": {"is_oa": False, "oa_status": "closed"}})
        assert "error" in await openaccess.download_pdf(_DOI)

        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://x/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[b"%PDF-1.4 fresh"]))
        await openaccess.download_pdf(_DOI, force_refresh=True)

        _oa_dest().unlink()  # force the plain call past the artifact short-circuit
        plain = await openaccess.download_pdf(_DOI)
        assert "error" not in plain, "the cleared negative entry came back"

    @pytest.mark.asyncio
    async def test_magic_bytes_reject_an_html_interstitial_labelled_as_pdf(self, monkeypatch):
        """``require_pdf`` is this path's trust boundary and the Content-Type is
        only advisory — a publisher serving an interstitial under
        ``application/pdf`` headers is the case the magic-byte sniff exists for."""
        _stub_get_work(monkeypatch, {"open_access": {"oa_url": "http://x/landing"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(
            monkeypatch,
            _mock_stream_response(
                chunks=[b"<html>Sign in to continue</html>"], content_type="application/pdf"
            ),
        )

        result = await openaccess.download_pdf(_DOI)
        assert "%PDF-" in result["error"]
        assert result["retryable"] is False
        assert not _oa_dest().exists()
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_publisher_404_names_the_url_and_is_negative_cached(self, monkeypatch):
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://pub.example/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(status_code=404))

        first = await openaccess.download_pdf(_DOI)
        # openaccess passes its own not_found_message; both halves are read by
        # the agent to tell "wrong URL" apart from "wrong paper".
        assert "http://pub.example/p.pdf" in first["error"]
        assert _DOI in first["error"]
        assert first["retryable"] is False
        assert "import_paper" in first["suggestion"], "a dead OA URL earns the hatch"

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("network hit on negative-cache hit")

        monkeypatch.setattr(openalex, "get_work", boom)
        monkeypatch.setattr(clients, "get_client", boom)
        assert await openaccess.download_pdf(_DOI) == first

    @pytest.mark.asyncio
    async def test_an_empty_body_is_retryable_and_not_negative_cached(self, monkeypatch):
        """A 200 with no bytes is a blip, not a fact about the paper — the
        %PDF- sniff cannot catch it because the loop body never runs."""
        resolves = 0

        async def counting_get_work(dois, **_kw):
            nonlocal resolves
            resolves += 1
            return {"best_oa_location": {"pdf_url": "http://x/p.pdf"}}

        monkeypatch.setattr(openalex, "get_work", counting_get_work)
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        _install_stream(monkeypatch, _mock_stream_response(chunks=[]))

        result = await openaccess.download_pdf(_DOI)
        assert result["retryable"] is True
        assert "empty body" in result["error"]
        assert "suggestion" not in result, "a blip is not hand-fetch work"
        assert not _oa_dest().exists()

        await openaccess.download_pdf(_DOI)
        assert resolves == 2

    @pytest.mark.asyncio
    async def test_get_client_bakes_in_the_user_agent_and_pdf_timeout(self):
        client = openaccess._get_client()
        assert client.headers["user-agent"].startswith("academic-tools-mcp/")
        assert client.timeout.read == openaccess._PDF_TIMEOUT_SECONDS

    @pytest.mark.asyncio
    async def test_the_pdf_timeout_reaches_the_request(self, monkeypatch):
        """``stream_to_file``'s ``timeout`` has no default so every provider
        states one; this pins that openaccess's actually rides the request."""
        requests: list[httpx.Request] = []
        client = _streaming_client(
            200, b"%PDF-1.4 body", content_type="application/pdf", requests=requests
        )
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": "http://pub.example/p.pdf"}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)
        try:
            result = await openaccess.download_pdf(_DOI)
        finally:
            await client.aclose()

        assert result["cached"] is False
        assert requests[0].extensions["timeout"]["read"] == openaccess._PDF_TIMEOUT_SECONDS

    @pytest.mark.asyncio
    async def test_concurrent_downloads_collapse_to_one_stream(self, monkeypatch):
        # Single-flight: five agents asking for the same DOI cost one OpenAlex
        # lookup and one publisher stream, not five of each.
        resolves = 0
        streams = 0
        gate = asyncio.Event()

        async def counting_get_work(dois, **_kw):
            nonlocal resolves
            resolves += 1
            return {"best_oa_location": {"pdf_url": "http://x/p.pdf"}}

        def make_stream(*_args, **_kwargs):
            @contextlib.asynccontextmanager
            async def cm():
                nonlocal streams
                streams += 1
                response = _mock_stream_response(chunks=[b"%PDF-1.4 shared"])
                async with response() as inner:
                    # Hold the stream open so followers pile up behind the
                    # single-flight slot before the leader resolves.
                    await gate.wait()
                    yield inner

            return cm()

        class GatedClient:
            stream = staticmethod(make_stream)

        monkeypatch.setattr(openalex, "get_work", counting_get_work)
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: GatedClient())

        tasks = [asyncio.create_task(openaccess.download_pdf(_DOI)) for _ in range(5)]
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(*tasks)

        assert streams == 1
        assert resolves == 1
        assert all(r["size_bytes"] == len(b"%PDF-1.4 shared") for r in results)


# --- stream_to_file content guard ------------------------------------------


def _stub_stream_client(stream_cm):
    class StubClient:
        def stream(self, *_args, **_kwargs):
            return stream_cm()

    return StubClient()


class TestRequirePdfGuard:
    @pytest.mark.asyncio
    async def test_rejects_html_content_type(self, tmp_path):
        dest = tmp_path / "out.pdf"
        client = _stub_stream_client(
            _mock_stream_response(
                chunks=[b"<html>paywall</html>"], content_type="text/html; charset=utf-8"
            )
        )
        result = await streaming.stream_to_file(
            client,
            "http://x/landing",
            dest,
            slot_factory=_passthrough_slot,
            namespace="openaccess",
            provider_label="OA download",
            require_pdf=True,
            timeout=_TIMEOUT,
        )
        assert "error" in result and result["retryable"] is False
        assert not dest.exists()

    @pytest.mark.asyncio
    async def test_rejects_missing_magic_bytes(self, tmp_path):
        dest = tmp_path / "out.pdf"
        # Content-Type lies (says octet-stream) but body isn't a PDF.
        client = _stub_stream_client(
            _mock_stream_response(
                chunks=[b"not a pdf at all"], content_type="application/octet-stream"
            )
        )
        result = await streaming.stream_to_file(
            client,
            "http://x/x",
            dest,
            slot_factory=_passthrough_slot,
            namespace="openaccess",
            provider_label="OA download",
            require_pdf=True,
            timeout=_TIMEOUT,
        )
        assert "error" in result and result["retryable"] is False
        assert "%PDF-" in result["error"]
        assert not dest.exists()

    @pytest.mark.asyncio
    async def test_accepts_octet_stream_with_valid_magic(self, tmp_path):
        dest = tmp_path / "out.pdf"
        client = _stub_stream_client(
            _mock_stream_response(
                chunks=[b"%PDF-1.5 body"], content_type="application/octet-stream"
            )
        )
        result = await streaming.stream_to_file(
            client,
            "http://x/x",
            dest,
            slot_factory=_passthrough_slot,
            namespace="openaccess",
            provider_label="OA download",
            require_pdf=True,
            timeout=_TIMEOUT,
        )
        assert "error" not in result
        assert dest.read_bytes() == b"%PDF-1.5 body"

    @pytest.mark.asyncio
    async def test_accepts_missing_content_type_with_valid_magic(self, tmp_path):
        dest = tmp_path / "out.pdf"
        client = _stub_stream_client(
            _mock_stream_response(chunks=[b"%PDF-1.5 body"], content_type="")
        )
        result = await streaming.stream_to_file(
            client,
            "http://x/x",
            dest,
            slot_factory=_passthrough_slot,
            namespace="openaccess",
            provider_label="OA download",
            require_pdf=True,
            timeout=_TIMEOUT,
        )
        assert "error" not in result
        assert dest.read_bytes() == b"%PDF-1.5 body"


# --- server dispatch gating ------------------------------------------------


class TestServerDispatch:
    @pytest.mark.asyncio
    async def test_refusal_when_not_opted_in(self):
        result = await pipeline._download_pdf_by_provider(_DOI, allow_oa_url=False)
        assert "Cannot auto-download" in result["error"]
        assert "allow_oa_url=True" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_routes_through_oa_download_when_opted_in(self, monkeypatch):
        called = {}

        async def fake_oa_download(identifier, *, force_refresh=False):
            called["id"] = identifier
            return {"path": "/x.pdf", "size_bytes": 10, "cached": False}

        monkeypatch.setattr(openaccess, "download_pdf", fake_oa_download)
        result = await pipeline._download_pdf_by_provider(_DOI, allow_oa_url=True)
        assert called["id"] == _DOI
        assert result["cached"] is False

    @pytest.mark.asyncio
    async def test_force_refresh_cascade_on_oa_path(self, monkeypatch):
        # A real OA re-download (cached=False) must drop the manual-namespace
        # markdown + section index, just like the native providers.

        target = manual.resolve_target(_DOI)
        ns, canonical = target["namespace"], target["canonical"]
        md_path = stems.markdown_path(ns, canonical)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text("stale markdown")
        cache.put(ns, "sections", stems.sections_key(canonical), {"sections": []})

        async def fake_oa_download(identifier, *, force_refresh=False):
            return {"path": "/x.pdf", "size_bytes": 10, "cached": False}

        monkeypatch.setattr(openaccess, "download_pdf", fake_oa_download)

        result = await pipeline._download_pdf_by_provider(
            _DOI, force_refresh=True, allow_oa_url=True
        )

        assert result["cascaded_invalidated"] == ["markdown", "sections"]
        assert not md_path.exists()
        assert cache.get(ns, "sections", stems.sections_key(canonical)) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "identifier",
        ["2301.00001", "10.1101/2020.01.01.000001", "10.18653/v1/2020.acl-main.1"],
        ids=["arxiv", "biorxiv", "acl"],
    )
    async def test_native_identifiers_never_reach_oa_download(self, identifier, monkeypatch):
        """``allow_oa_url=True`` is the generic-DOI escape hatch, not a
        provider override. ``openaccess.download_pdf`` resolves its dest
        through ``manual.resolve_target`` unconditionally, so a native id
        reaching it would write the PDF into that provider's namespace while
        filing the negative verdict under ``openaccess``."""

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("a native identifier reached the OA path")

        monkeypatch.setattr(openaccess, "download_pdf", boom)

        async def fake_native(_id, *, force_refresh=False):
            return {"path": "/x.pdf", "size_bytes": 10, "cached": True}

        for mod in (arxiv, biorxiv, acl):
            monkeypatch.setattr(mod, "download_pdf", fake_native)

        result = await pipeline._download_pdf_by_provider(identifier, allow_oa_url=True)
        assert result["cached"] is True


class TestRedirectChase:
    """The OA URL is OpenAlex's, but the host that serves the bytes need not be."""

    _START = "https://publisher.example/landing.pdf"

    @pytest.mark.asyncio
    async def test_a_redirect_to_another_host_is_followed(self, tmp_path):
        sent: list = []
        client = _streaming_client(
            200,
            b"%PDF-1.7 real bytes",
            content_type="application/pdf",
            requests=sent,
            redirect_from=self._START,
            follow_redirects=True,
        )
        try:
            result = await streaming.stream_to_file(
                client,
                self._START,
                tmp_path / "out.pdf",
                slot_factory=_passthrough_slot,
                namespace="oa_download",
                provider_label="OA download",
                require_pdf=True,
                timeout=_TIMEOUT,
            )
        finally:
            await client.aclose()

        assert "error" not in result, result.get("error")
        assert [str(r.url) for r in sent] == [self._START, "https://cdn.example/final.pdf"]

    @pytest.mark.asyncio
    async def test_the_oa_client_follows_redirects(self):
        """A real OA link almost always 302s, so the pooled client must chase."""
        captured: list[dict] = []

        def spy(name, **kwargs):
            captured.append(kwargs)
            return MagicMock()

        with mock.patch.object(clients, "get_client", spy):
            openaccess._get_client()

        assert captured[0]["follow_redirects"] is True

    @pytest.mark.asyncio
    async def test_a_redirect_to_an_unsupported_protocol_is_definitive(self, monkeypatch):
        """A publisher 302 to ``ftp://`` must not masquerade as a transient
        network error — it is a definitive failure for this OA link,
        negative-cached and decorated with the ``import_paper`` hint."""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.scheme not in ("http", "https"):
                raise httpx.UnsupportedProtocol(
                    f"Request URL has an unsupported protocol '{request.url.scheme}://'.",
                    request=request,
                )
            return httpx.Response(302, headers={"location": "ftp://ftp.example.org/paper.pdf"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": self._START}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)
        try:
            first = await openaccess.download_pdf(_DOI)
        finally:
            await client.aclose()

        assert "invalid URL" in first["error"]
        assert first["retryable"] is False
        assert "import_paper" in first["suggestion"]

        def boom(*_a, **_k):  # pragma: no cover - must not be called
            raise AssertionError("network hit on negative-cache hit")

        monkeypatch.setattr(openalex, "get_work", boom)
        monkeypatch.setattr(clients, "get_client", boom)
        assert await openaccess.download_pdf(_DOI) == first

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "unsafe_target",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8080/internal.pdf",
            "http://localhost/admin.pdf",
            "http://10.0.0.1/corp.pdf",
            "http://[::1]/loopback.pdf",
            "http://[::ffff:169.254.169.254]/mapped.pdf",
            "file:///etc/passwd",
        ],
    )
    async def test_a_redirect_to_a_non_public_host_is_refused_before_connecting(
        self, unsafe_target: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A redirect hop to a private, loopback, link-local, or non-HTTP target
        must be blocked before the transport ever sends the redirected request,
        and classified as a definitive (`retryable: False`) failure."""
        contacted: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            contacted.append(str(request.url))
            return httpx.Response(302, headers={"location": unsafe_target})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        _stub_get_work(monkeypatch, {"best_oa_location": {"pdf_url": self._START}})
        monkeypatch.setattr(openaccess, "_request_slot", _passthrough_slot)
        monkeypatch.setattr(clients, "get_client", lambda *a, **kw: client)
        try:
            result = await openaccess.download_pdf(_DOI)
        finally:
            await client.aclose()

        assert contacted == [self._START]
        assert "invalid URL" in result["error"]
        assert result["retryable"] is False
        assert "import_paper" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_stream_to_file_rejects_initial_non_public_url(self, tmp_path: Path) -> None:
        client = MagicMock()
        result = await streaming.stream_to_file(
            client,
            "http://127.0.0.1/secret.pdf",
            tmp_path / "out.pdf",
            slot_factory=_passthrough_slot,
            namespace="oa_download",
            provider_label="OA download",
            require_pdf=True,
            timeout=_TIMEOUT,
        )
        assert "invalid URL" in result["error"]
        assert result["retryable"] is False
        client.stream.assert_not_called()
