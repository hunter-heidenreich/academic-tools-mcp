"""Unit tests for ``providers/openreview.py`` and ``providers/openreview_parse.py``."""

from __future__ import annotations

import pytest

from academic_tools_mcp.net import http, stats
from academic_tools_mcp.providers import openreview
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import BAD_JSON, Resp, stub_json_responses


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
