"""Unit tests for ``providers/openreview.py`` and ``providers/openreview_parse.py``."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from academic_tools_mcp.net import http, stats
from academic_tools_mcp.providers import openreview
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import BAD_JSON, Resp, stub_json_responses, stub_transport


def _v2_note(
    note_id: str = "sGpCzsfd1K",
    *,
    title: str = "ChartMimic",
    authors: list[str] | None = None,
    venue: str = "ICLR 2025 Poster",
    venueid: str = "ICLR.cc/2025/Conference",
    domain: str = "ICLR.cc/2025/Conference",
    pdf: str | None = "/pdf/abc.pdf",
    bibtex: str | None = "@inproceedings{yang2025chartmimic, title={ChartMimic}}",
    pdate: int | None = 1_737_562_205_216,
    cdate: int | None = 1_726_306_251_569,
) -> dict:
    content: dict = {
        "title": {"value": title},
        "authors": {"value": ["Cheng Yang", "Chufan Shi"] if authors is None else authors},
        "abstract": {"value": "An abstract."},
        "venue": {"value": venue},
        "venueid": {"value": venueid},
    }
    if pdf is not None:
        content["pdf"] = {"value": pdf}
    if bibtex is not None:
        content["_bibtex"] = {"value": bibtex}
    return {
        "id": note_id,
        "forum": note_id,
        "replyto": None,
        "domain": domain,
        "invitations": [f"{domain}/-/Submission"],
        "cdate": cdate,
        "pdate": pdate,
        "content": content,
    }


def _v1_note(
    note_id: str = "cGDAkQo1C0p",
    *,
    title: str = "Reversible Instance Normalization",
    authors: list[str] | None = None,
    venue: str = "ICLR 2022 Poster",
    venueid: str = "ICLR.cc/2022/Conference",
    invitation: str = "ICLR.cc/2022/Conference/-/Blind_Submission",
    pdf: str | None = "/pdf/revin.pdf",
    bibtex: str | None = "@inproceedings{kim2022revin, title={RevIN}}",
) -> dict:
    content: dict = {
        "title": title,
        "authors": ["Taesung Kim"] if authors is None else authors,
        "abstract": "Normalization for time series.",
        "venue": venue,
        "venueid": venueid,
    }
    if pdf is not None:
        content["pdf"] = pdf
    if bibtex is not None:
        content["_bibtex"] = bibtex
    return {
        "id": note_id,
        "forum": note_id,
        "replyto": None,
        "invitation": invitation,
        "content": content,
    }


class TestParsing:
    def test_unwrap_field_handles_v2_envelope_and_v1_plain(self):
        assert openreview.unwrap_field({"value": "hello"}) == "hello"
        assert openreview.unwrap_field({"value": None}) is None
        assert openreview.unwrap_field("plain") == "plain"
        assert openreview.unwrap_field(["a", "b"]) == ["a", "b"]
        assert openreview.unwrap_field({"other": 1}) == {"other": 1}

    def test_parse_v2_note_extracts_all_fields(self):
        parsed = openreview.parse_note(_v2_note())
        assert parsed is not None
        assert parsed["openreview_id"] == "sGpCzsfd1K"
        assert parsed["forum"] == "sGpCzsfd1K"
        assert parsed["title"] == "ChartMimic"
        assert parsed["authors"] == ["Cheng Yang", "Chufan Shi"]
        assert parsed["venue"] == "ICLR 2025 Poster"
        assert parsed["venueid"] == "ICLR.cc/2025/Conference"
        assert parsed["year"] == 2025
        assert parsed["url"] == "https://openreview.net/forum?id=sGpCzsfd1K"
        assert parsed["has_pdf"] is True
        assert parsed["is_dblp"] is False
        assert parsed["bibtex"] == "@inproceedings{yang2025chartmimic, title={ChartMimic}}"

    def test_parse_v1_note_extracts_plain_fields(self):
        parsed = openreview.parse_note(_v1_note())
        assert parsed is not None
        assert parsed["openreview_id"] == "cGDAkQo1C0p"
        assert parsed["venue"] == "ICLR 2022 Poster"
        assert parsed["year"] == 2022
        assert parsed["is_dblp"] is False
        assert parsed["has_pdf"] is True

    @pytest.mark.parametrize(
        "note",
        [
            pytest.param({"id": "1", "domain": "DBLP.org", "content": {}}, id="domain"),
            pytest.param(
                {"id": "2", "content": {"venueid": {"value": "dblp.org/journals/CORR/2024"}}},
                id="venueid_v2",
            ),
            pytest.param(
                {"id": "3", "invitation": "dblp.org/-/record", "content": {}}, id="inv_v1"
            ),
            pytest.param(
                {
                    "id": "4",
                    "invitations": ["OpenReview.net/Public_Article/DBLP.org/-/Record"],
                    "content": {},
                },
                id="inv_v2",
            ),
        ],
    )
    def test_dblp_detection(self, note):
        parsed = openreview.parse_note(note)
        assert parsed is not None
        assert parsed["is_dblp"] is True

    def test_year_precedence_venue_over_pdate_over_cdate(self):
        # cdate is 2024 (submission), venue says 2025 -> 2025 wins.
        note = {"cdate": 1_726_306_251_569, "pdate": 1_737_562_205_216}
        assert openreview.extract_year(note, venue="ICLR 2025 Poster") == 2025
        # No venue year -> venueid year wins.
        assert openreview.extract_year(note, venue="Accepted", venueid="COLM/2025/Conf") == 2025
        # Neither venue nor venueid -> pdate (2025) beats cdate (2024).
        assert openreview.extract_year(note, venue=None, venueid=None) == 2025
        # Only cdate -> 2024.
        assert openreview.extract_year({"cdate": 1_726_306_251_569}) == 2024
        # Out-of-range / non-int timestamps degrade cleanly to None.
        assert openreview.extract_year({"pdate": -1, "cdate": "not-an-int"}) is None

    def test_parse_note_rejects_missing_id_or_non_dict(self):
        assert openreview.parse_note("bad") is None
        assert openreview.parse_note({}) is None
        assert openreview.parse_note({"id": "  "}) is None

    @pytest.mark.parametrize(
        "payload",
        [None, [], "str", 42, {}, {"notes": "not-a-list"}],
    )
    def test_parse_search_response_rejects_wrong_shape(self, payload):
        assert openreview.parse_search_response(payload) is None

    def test_parse_search_response_defaults_bad_count_to_zero(self):
        parsed = openreview.parse_search_response({"count": -5, "notes": [_v2_note(), "junk"]})
        assert parsed is not None
        assert parsed["total_results"] == 0
        assert len(parsed["notes"]) == 1


class TestSearchNotes:
    @pytest.mark.asyncio
    async def test_empty_query_makes_no_network_call(self, monkeypatch):
        called = 0

        async def _fail(*args, **kwargs):
            nonlocal called
            called += 1
            raise AssertionError("should not hit network")

        monkeypatch.setattr(openreview, "_throttled_get", _fail)
        result = await openreview.search_notes("   ")
        assert result == {"total_results": 0, "notes": []}
        assert called == 0

    @pytest.mark.asyncio
    async def test_v2_search_sends_forum_and_field_and_caches(self, monkeypatch):
        payload = {"count": 2, "notes": [_v2_note(), _v2_note("qFsUkWcQvy", domain="DBLP.org")]}
        seen = stub_json_responses(monkeypatch, Resp(200, payload), provider=openreview)

        first = await openreview.search_notes("ChartMimic", field="title", limit=5, offset=0)
        second = await openreview.search_notes("chartmimic", field="title", limit=5, offset=0)

        assert len(seen) == 1
        assert seen[0].url.host == "api2.openreview.net"
        assert seen[0].url.path == "/notes/search"
        assert seen[0].url.params["term"] == "ChartMimic"
        assert seen[0].url.params["source"] == "forum"
        assert seen[0].url.params["content"] == "title"
        assert seen[0].url.params["limit"] == "5"
        assert seen[0].url.params["offset"] == "0"
        assert first == second
        assert first["total_results"] == 2
        assert len(first["notes"]) == 2

        # Non-DBLP note was warmed; DBLP mirror was not.
        warmed = cache.get(openreview.NAMESPACE, "notes", "sGpCzsfd1K", count=False)
        assert warmed is not None and warmed["venue"] == "ICLR 2025 Poster"
        assert cache.get(openreview.NAMESPACE, "notes", "qFsUkWcQvy", count=False) is None

    @pytest.mark.asyncio
    async def test_warm_notes_does_not_overwrite_existing_or_bump_hits(self, monkeypatch):
        cache.put(
            openreview.NAMESPACE,
            "notes",
            "sGpCzsfd1K",
            {"openreview_id": "sGpCzsfd1K", "custom": True},
        )
        stub_json_responses(
            monkeypatch,
            Resp(200, {"count": 1, "notes": [_v2_note()]}),
            provider=openreview,
        )

        await openreview.search_notes("ChartMimic")

        stored = cache.get(openreview.NAMESPACE, "notes", "sGpCzsfd1K", count=False)
        assert stored is not None and stored.get("custom") is True
        snap = stats.snapshot()["providers"].get(openreview.NAMESPACE, {})
        assert snap.get("cache_hits", 0) == 0

    @pytest.mark.asyncio
    async def test_v1_search_hits_legacy_host_without_content_when_all(self, monkeypatch):
        seen = stub_json_responses(
            monkeypatch,
            Resp(200, {"count": 1, "notes": [_v1_note()]}),
            provider=openreview,
        )

        result = await openreview.search_notes(
            "Reversible Instance Normalization", api_version="v1"
        )

        assert len(seen) == 1
        assert seen[0].url.host == "api.openreview.net"
        assert "content" not in seen[0].url.params
        assert result["notes"][0]["openreview_id"] == "cGDAkQo1C0p"
        assert result["notes"][0]["year"] == 2022

    @pytest.mark.asyncio
    async def test_force_refresh_bypasses_search_cache(self, monkeypatch):
        seen = stub_json_responses(
            monkeypatch,
            Resp(200, {"count": 1, "notes": [_v2_note(title="First")]}),
            Resp(200, {"count": 1, "notes": [_v2_note(title="Second")]}),
            provider=openreview,
        )

        r1 = await openreview.search_notes("ChartMimic")
        r2 = await openreview.search_notes("ChartMimic", force_refresh=True)

        assert len(seen) == 2
        assert r1["notes"][0]["title"] == "First"
        assert r2["notes"][0]["title"] == "Second"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_body", [BAD_JSON, {"notes": "oops"}, ["wrong"]])
    async def test_bad_json_or_wrong_shape_is_retryable_and_uncached(self, monkeypatch, bad_body):
        seen = stub_json_responses(
            monkeypatch,
            Resp(200, bad_body),
            Resp(200, {"count": 1, "notes": [_v2_note()]}),
            provider=openreview,
        )

        first = await openreview.search_notes("ChartMimic")
        second = await openreview.search_notes("ChartMimic")

        assert "error" in first and first["retryable"] is True
        assert "not_found" not in first
        assert len(seen) == 2
        assert second["total_results"] == 1

    @pytest.mark.asyncio
    async def test_backpressure_surfaces_structured_error(self, monkeypatch):
        async def _bp(*args, **kwargs):
            raise http.LocalBackpressureError(openreview.LABEL, 3, 3, 3.33)

        monkeypatch.setattr(openreview, "_throttled_get", _bp)
        result = await openreview.search_notes("ChartMimic")
        assert result["retryable"] is True
        assert result["backpressure"] is True


class TestIdentifierParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("openreview:sGpCzsfd1K", "sGpCzsfd1K"),
            ("OPENREVIEW:cGDAkQo1C0p", "cGDAkQo1C0p"),
            ("  openreview:VIO0-ElW2q7  ", "VIO0-ElW2q7"),
            ("https://openreview.net/forum?id=sGpCzsfd1K", "sGpCzsfd1K"),
            ("http://www.openreview.net/pdf?id=pakYu-Iz9S&noteId=abc", "pakYu-Iz9S"),
            ("openreview.net/forum?id=sGpCzsfd1K", "sGpCzsfd1K"),
        ],
    )
    def test_valid_spellings_preserve_case(self, raw, expected):
        assert openreview.is_openreview_id(raw) is True
        assert openreview.extract_openreview_id(raw) == expected
        assert openreview.canonical_key(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "sGpCzsfd1K",  # bare IDs must not be claimed
            "openreview:",
            "openreview:ab",
            "openreview:..",
            "openreview:a/b",
            "https://arxiv.org/abs/2301.00001",
            "https://openreview.net/group?id=ICLR.cc/2025/Conference",
            "https://openreview.net/forum",
            "https://openreview.net/forum?id=a/b",
        ],
    )
    def test_invalid_or_bare_identifiers_rejected(self, raw):
        assert openreview.is_openreview_id(raw) is False
        assert openreview.extract_openreview_id(raw) is None


def _set_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENREVIEW_USERNAME", "user@example.org")
    monkeypatch.setenv("OPENREVIEW_PASSWORD", "secret-pass")


def _json_resp(status: int, body: object) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"},
        content=json.dumps(body).encode(),
    )


class TestGetNoteAndAuth:
    @pytest.mark.asyncio
    async def test_invalid_identifier_refused_without_network(self, monkeypatch):
        called = 0

        def _fail(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called += 1
            raise AssertionError("should not hit network")

        stub_transport(monkeypatch, _fail, provider=openreview)
        result = await openreview.get_note("bare-not-openreview")
        assert result["not_found"] is True
        assert called == 0

    @pytest.mark.asyncio
    async def test_missing_credentials_returns_non_retryable_error_without_network(
        self, monkeypatch
    ):
        called = 0

        def _fail(request: httpx.Request) -> httpx.Response:
            nonlocal called
            called += 1
            raise AssertionError("should not hit network")

        stub_transport(monkeypatch, _fail, provider=openreview)
        result = await openreview.get_note("openreview:sGpCzsfd1K")
        assert "error" in result
        assert result["retryable"] is False
        assert "not_found" not in result
        assert "OPENREVIEW_USERNAME" in result["error"]
        assert called == 0

    @pytest.mark.asyncio
    async def test_warmed_note_cache_hit_works_without_credentials(self, monkeypatch):
        warmed = openreview.parse_note(_v2_note())
        assert warmed is not None
        cache.put(openreview.NAMESPACE, "notes", "sGpCzsfd1K", warmed)

        result = await openreview.get_note("https://openreview.net/forum?id=sGpCzsfd1K")
        assert result["openreview_id"] == "sGpCzsfd1K"
        assert result["venue"] == "ICLR 2025 Poster"

    @pytest.mark.asyncio
    async def test_v2_login_and_fetch_caches_note_and_reuses_token(self, monkeypatch):
        _set_creds(monkeypatch)
        logins = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal logins
            if request.method == "POST" and request.url.path == "/login":
                logins += 1
                assert request.url.host == "api2.openreview.net"
                body = json.loads(request.content.decode())
                assert body == {"id": "user@example.org", "password": "secret-pass"}
                return _json_resp(200, {"token": "tok-v2", "tokenExpiresIn": 86400})
            if request.method == "GET" and request.url.path == "/notes":
                assert request.headers.get("authorization") == "Bearer tok-v2"
                nid = request.url.params["id"]
                return _json_resp(200, {"notes": [_v2_note(nid)]})
            raise AssertionError(f"unexpected request: {request.method} {request.url}")

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        first = await openreview.get_note("openreview:sGpCzsfd1K")
        # Alternate spelling hits positive cache with 0 network calls.
        second = await openreview.get_note("https://openreview.net/forum?id=sGpCzsfd1K")
        # Second distinct ID reuses the cached bearer token (no second /login).
        third = await openreview.get_note("openreview:otherNote1")

        assert first["openreview_id"] == "sGpCzsfd1K"
        assert second == first
        assert third["openreview_id"] == "otherNote1"
        assert logins == 1
        assert len(seen) == 3  # 1 login + 2 note GETs

    @pytest.mark.asyncio
    async def test_401_triggers_single_relogin_and_retry(self, monkeypatch):
        _set_creds(monkeypatch)
        logins = 0
        gets = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal logins, gets
            if request.method == "POST" and request.url.path == "/login":
                logins += 1
                return _json_resp(200, {"token": f"tok-{logins}"})
            if request.method == "GET" and request.url.path == "/notes":
                gets += 1
                if gets == 1:
                    assert request.headers.get("authorization") == "Bearer tok-1"
                    return _json_resp(401, {"name": "Unauthorized"})
                assert request.headers.get("authorization") == "Bearer tok-2"
                return _json_resp(200, {"notes": [_v2_note()]})
            raise AssertionError(f"unexpected: {request}")

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.get_note("openreview:sGpCzsfd1K")
        assert result["openreview_id"] == "sGpCzsfd1K"
        assert logins == 2
        assert gets == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403])
    async def test_login_rejection_is_non_retryable_and_uncached(self, monkeypatch, status):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            return _json_resp(status, {"name": "ForbiddenError"})

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        r1 = await openreview.get_note("openreview:sGpCzsfd1K")
        r2 = await openreview.get_note("openreview:sGpCzsfd1K")
        assert r1["retryable"] is False
        assert "not_found" not in r1
        assert r2["retryable"] is False
        assert len(seen) == 2  # uncached

    @pytest.mark.asyncio
    async def test_login_bad_payload_is_retryable(self, monkeypatch):
        _set_creds(monkeypatch)
        stub_transport(
            monkeypatch, lambda _r: _json_resp(200, {"no_token": True}), provider=openreview
        )

        result = await openreview.get_note("openreview:sGpCzsfd1K")
        assert "error" in result and result["retryable"] is True

    @pytest.mark.asyncio
    async def test_v2_miss_falls_back_to_v1(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/login":
                tok = "tok-v2" if request.url.host == "api2.openreview.net" else "tok-v1"
                return _json_resp(200, {"token": tok})
            if request.url.host == "api2.openreview.net":
                return _json_resp(200, {"notes": []})
            if request.url.host == "api.openreview.net":
                assert request.headers.get("authorization") == "Bearer tok-v1"
                return _json_resp(200, {"notes": [_v1_note("cGDAkQo1C0p")]})
            raise AssertionError(f"unexpected: {request}")

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.get_note("openreview:cGDAkQo1C0p")
        assert result["openreview_id"] == "cGDAkQo1C0p"
        assert result["venue"] == "ICLR 2022 Poster"
        assert result["year"] == 2022

    @pytest.mark.asyncio
    async def test_miss_on_both_v2_and_v1_is_negative_cached(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": "tok"})
            return _json_resp(404, {"name": "NotFoundError"})

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        r1 = await openreview.get_note("openreview:missing1234")
        r2 = await openreview.get_note("openreview:missing1234")
        assert r1["not_found"] is True
        assert r2["not_found"] is True
        # 2 logins + 2 404s on first call; 0 calls on second (negative cache hit).
        assert len(seen) == 4

    @pytest.mark.asyncio
    async def test_transient_v2_error_does_not_fall_back_or_negative_cache(self, monkeypatch):
        _set_creds(monkeypatch)
        hosts_hit: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hosts_hit.append(request.url.host)
            if request.method == "POST":
                return _json_resp(200, {"token": "tok"})
            return _json_resp(503, {"error": "down"})

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.get_note("openreview:sGpCzsfd1K")
        assert result["retryable"] is True
        assert "api.openreview.net" not in hosts_hit
        assert cache.get_negative(openreview.NAMESPACE, "notes", "sGpCzsfd1K") is None

    @pytest.mark.asyncio
    async def test_concurrent_note_fetches_coalesce_login(self, monkeypatch):
        _set_creds(monkeypatch)
        logins = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal logins
            await asyncio.sleep(0)
            if request.method == "POST":
                logins += 1
                return _json_resp(200, {"token": "tok-shared"})
            return _json_resp(200, {"notes": [_v2_note(request.url.params["id"])]})

        stub_transport(monkeypatch, handler, provider=openreview)

        r1, r2 = await asyncio.gather(
            openreview.get_note("openreview:noteOne123"),
            openreview.get_note("openreview:noteTwo456"),
        )
        assert r1["openreview_id"] == "noteOne123"
        assert r2["openreview_id"] == "noteTwo456"
        assert logins == 1


_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


class TestDownloadPdf:
    @pytest.mark.asyncio
    async def test_invalid_identifier_refused_without_network(self):
        result = await openreview.download_pdf("bare-not-openreview")
        assert result["not_found"] is True

    @pytest.mark.asyncio
    async def test_cached_pdf_serves_without_credentials(self):
        dest = openreview.pdf_path("sGpCzsfd1K")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_PDF_BYTES)

        result = await openreview.download_pdf("openreview:sGpCzsfd1K")
        assert result["cached"] is True
        assert result["openreview_id"] == "sGpCzsfd1K"
        assert result["size_bytes"] == len(_PDF_BYTES)

    @pytest.mark.asyncio
    async def test_missing_credentials_not_negative_cached(self):
        result = await openreview.download_pdf("openreview:sGpCzsfd1K")
        assert result["retryable"] is False
        assert "OPENREVIEW_USERNAME" in result["error"]
        assert cache.get_negative(openreview.NAMESPACE, "downloads", "sGpCzsfd1K") is None

    @pytest.mark.asyncio
    async def test_v2_pdf_download_streams_and_caches(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/login":
                return _json_resp(200, {"token": "tok-pdf"})
            if request.method == "GET" and request.url.path == "/pdf":
                assert request.url.host == "api2.openreview.net"
                assert request.url.params["id"] == "sGpCzsfd1K"
                assert request.headers.get("authorization") == "Bearer tok-pdf"
                return httpx.Response(
                    200,
                    headers={"content-type": "application/pdf"},
                    content=_PDF_BYTES,
                )
            raise AssertionError(f"unexpected: {request}")

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        first = await openreview.download_pdf("openreview:sGpCzsfd1K")
        second = await openreview.download_pdf("https://openreview.net/pdf?id=sGpCzsfd1K")

        assert first["cached"] is False
        assert first["openreview_id"] == "sGpCzsfd1K"
        assert first["size_bytes"] == len(_PDF_BYTES)
        assert second["cached"] is True
        assert len(seen) == 2  # 1 login + 1 PDF stream

    @pytest.mark.asyncio
    async def test_401_on_pdf_relogins_and_retries(self, monkeypatch):
        _set_creds(monkeypatch)
        logins = 0
        gets = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal logins, gets
            if request.method == "POST":
                logins += 1
                return _json_resp(200, {"token": f"tok-{logins}"})
            gets += 1
            if gets == 1:
                return httpx.Response(401, content=b"Unauthorized")
            assert request.headers.get("authorization") == "Bearer tok-2"
            return httpx.Response(
                200, headers={"content-type": "application/pdf"}, content=_PDF_BYTES
            )

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.download_pdf("openreview:sGpCzsfd1K")
        assert result["cached"] is False
        assert logins == 2
        assert gets == 2

    @pytest.mark.asyncio
    async def test_v2_404_falls_back_to_v1_pdf(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": f"tok-{request.url.host}"})
            if request.url.host == "api2.openreview.net":
                return httpx.Response(404, content=b"Not Found")
            if request.url.host == "api.openreview.net":
                assert request.headers.get("authorization") == "Bearer tok-api.openreview.net"
                return httpx.Response(
                    200, headers={"content-type": "application/pdf"}, content=_PDF_BYTES
                )
            raise AssertionError(f"unexpected: {request}")

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.download_pdf("openreview:cGDAkQo1C0p")
        assert result["cached"] is False
        assert result["openreview_id"] == "cGDAkQo1C0p"
        assert openreview.pdf_path("cGDAkQo1C0p").read_bytes() == _PDF_BYTES

    @pytest.mark.asyncio
    async def test_dual_404_is_negative_cached(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": "tok"})
            return httpx.Response(404, content=b"Not Found")

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        r1 = await openreview.download_pdf("openreview:missing1234")
        r2 = await openreview.download_pdf("openreview:missing1234")

        assert r1["retryable"] is False
        assert r2["retryable"] is False
        # 2 logins + 2 404s on first call; 0 new HTTP requests on second (negative cache).
        assert len(seen) == 4


def _v2_forum_notes(forum_id: str = "sGpCzsfd1K") -> list[dict]:
    return [
        _v2_note(forum_id),
        {
            "id": "dec1",
            "forum": forum_id,
            "invitations": ["ICLR.cc/2025/Conference/Submission723/-/Decision"],
            "cdate": 1_737_562_205_216,
            "content": {
                "decision": {"value": "Accept (Poster)"},
                "comment": {"value": "Solid benchmark with clear evaluation."},
            },
        },
        {
            "id": "rev1",
            "forum": forum_id,
            "invitations": ["ICLR.cc/2025/Conference/Submission723/-/Official_Review"],
            "cdate": 1_731_000_000_000,
            "content": {
                "rating": {"value": 8},
                "confidence": {"value": 4},
                "soundness": {"value": 3},
                "presentation": {"value": 4},
                "contribution": {"value": 3},
                "summary": {"value": "Evaluates chart-to-code generation."},
                "strengths": {"value": "Well-curated dataset."},
                "weaknesses": {"value": "Limited model coverage."},
                "questions": {"value": "Any human eval?"},
            },
        },
        {
            "id": "reb1",
            "forum": forum_id,
            "invitations": ["ICLR.cc/2025/Conference/Submission723/-/Rebuttal"],
            "content": {"rebuttal": {"value": "Thanks!"}},
        },
        {
            "id": "com1",
            "forum": forum_id,
            "invitations": ["ICLR.cc/2025/Conference/Submission723/-/Official_Comment"],
            "content": {"comment": {"value": "Follow-up."}},
        },
    ]


def _v1_forum_notes(forum_id: str = "cGDAkQo1C0p") -> list[dict]:
    return [
        _v1_note(forum_id),
        {
            "id": "dec-v1",
            "forum": forum_id,
            "invitation": "ICLR.cc/2022/Conference/Paper2724/-/Decision",
            "content": {"decision": "Accept (Poster)", "comment": "Strong empirical gains."},
        },
        {
            "id": "rev-v1",
            "forum": forum_id,
            "invitation": "ICLR.cc/2022/Conference/Paper2724/-/Official_Review",
            "cdate": 1_636_000_000_000,
            "content": {
                "recommendation": "8: accept, good paper",
                "confidence": "4: You are confident in your assessment",
                "summary_of_the_paper": "Reversible instance normalization.",
                "main_review": "Simple and effective method.",
            },
        },
    ]


class TestForumReviews:
    def test_parse_v2_forum_extracts_decision_reviews_and_counts(self):
        parsed = openreview.parse_forum_reviews(_v2_forum_notes(), "sGpCzsfd1K")
        assert parsed is not None
        assert parsed["decision"] == "Accept (Poster)"
        assert parsed["meta_review"] == "Solid benchmark with clear evaluation."
        assert parsed["review_count"] == 1
        assert parsed["rebuttal_count"] == 1
        assert parsed["comment_count"] == 1
        rev = parsed["reviews"][0]
        assert rev["review_id"] == "rev1"
        assert rev["rating"] == 8
        assert rev["confidence"] == 4
        assert rev["soundness"] == 3
        assert rev["strengths"] == "Well-curated dataset."
        assert rev["weaknesses"] == "Limited model coverage."

    def test_parse_v1_forum_extracts_plain_fields(self):
        parsed = openreview.parse_forum_reviews(_v1_forum_notes(), "cGDAkQo1C0p")
        assert parsed is not None
        assert parsed["decision"] == "Accept (Poster)"
        assert parsed["review_count"] == 1
        rev = parsed["reviews"][0]
        assert rev["rating"] == "8: accept, good paper"
        assert rev["summary"] == "Reversible instance normalization."
        assert rev["strengths"] == "Simple and effective method."

    @pytest.mark.asyncio
    async def test_get_forum_reviews_v2_and_caches(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": "tok-rev"})
            assert request.url.host == "api2.openreview.net"
            assert request.url.params["forum"] == "sGpCzsfd1K"
            return _json_resp(200, {"notes": _v2_forum_notes()})

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        first = await openreview.get_forum_reviews("openreview:sGpCzsfd1K")
        second = await openreview.get_forum_reviews("https://openreview.net/forum?id=sGpCzsfd1K")

        assert first["decision"] == "Accept (Poster)"
        assert second == first
        assert len(seen) == 2  # 1 login + 1 forum GET

    @pytest.mark.asyncio
    async def test_get_forum_reviews_falls_back_to_v1(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": "tok"})
            if request.url.host == "api2.openreview.net":
                return _json_resp(200, {"notes": []})
            return _json_resp(200, {"notes": _v1_forum_notes()})

        stub_transport(monkeypatch, handler, provider=openreview)

        result = await openreview.get_forum_reviews("openreview:cGDAkQo1C0p")
        assert result["decision"] == "Accept (Poster)"
        assert result["review_count"] == 1

    @pytest.mark.asyncio
    async def test_get_forum_reviews_missing_credentials_uncached(self):
        result = await openreview.get_forum_reviews("openreview:sGpCzsfd1K")
        assert result["retryable"] is False
        assert cache.get_negative(openreview.NAMESPACE, "reviews", "sGpCzsfd1K") is None

    @pytest.mark.asyncio
    async def test_get_forum_reviews_dual_miss_negative_cached(self, monkeypatch):
        _set_creds(monkeypatch)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return _json_resp(200, {"token": "tok"})
            return _json_resp(404, {"name": "NotFoundError"})

        seen = stub_transport(monkeypatch, handler, provider=openreview)

        r1 = await openreview.get_forum_reviews("openreview:missing1234")
        r2 = await openreview.get_forum_reviews("openreview:missing1234")
        assert r1["not_found"] is True
        assert r2["not_found"] is True
        assert len(seen) == 4
