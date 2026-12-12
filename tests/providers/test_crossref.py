import asyncio
from urllib.parse import urlsplit

import httpx
import pytest

from academic_tools_mcp.net import clients, stats
from academic_tools_mcp.providers import crossref
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON as _BAD_JSON,
    Resp as _Resp,
    stub_json_responses,
)


def _work_response(doi="10.1234/x"):
    """A minimal valid Crossref /works response wrapping one work."""
    return {"message": {"DOI": doi, "title": ["A Great Work"], "type": "journal-article"}}


def _search_response(items, total=None):
    """A minimal valid Crossref /works search response."""
    message: dict = {"items": items}
    if total is not None:
        message["total-results"] = total
    return {"message": message}


# ---------------------------------------------------------------------------
# search_works parameter building
# ---------------------------------------------------------------------------


class TestSearchWorksParams:
    @pytest.mark.asyncio
    async def test_builds_params_with_year(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch, _search_response([], total=42), provider=crossref
        )

        result = await crossref.search_works("some title", year=2022, rows=3)

        # total_results is the upstream match count, not len(items).
        assert result == {"items": [], "total_results": 42}
        params = dict(requests[0].url.params)
        assert params["query.bibliographic"] == "some title"
        assert params["rows"] == "3"
        assert "from-pub-date:2022" in params["filter"]
        assert "until-pub-date:2022" in params["filter"]

    @pytest.mark.asyncio
    async def test_builds_params_without_year(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _search_response([]), provider=crossref)

        result = await crossref.search_works("some title", rows=5)

        params = dict(requests[0].url.params)
        assert "filter" not in params
        assert params["rows"] == "5"
        # No `total-results` upstream reports None, not 0 — "unknown" and "none".
        assert result == {"items": [], "total_results": None}

    @pytest.mark.parametrize(
        ("requested", "sent"),
        [
            (-5, "1"),
            (0, "1"),
            (1, "1"),  # at the floor
            (crossref.MAX_SEARCH_ROWS - 1, str(crossref.MAX_SEARCH_ROWS - 1)),
            (crossref.MAX_SEARCH_ROWS, str(crossref.MAX_SEARCH_ROWS)),  # at the cap
            (crossref.MAX_SEARCH_ROWS + 1, str(crossref.MAX_SEARCH_ROWS)),  # one past
            (10_000, str(crossref.MAX_SEARCH_ROWS)),
        ],
    )
    @pytest.mark.asyncio
    async def test_rows_is_clamped_to_the_published_bound(self, monkeypatch, requested, sent):
        """Asserted on the params sent: this was two tests asserting
        ``min(max(100, 1), 20) == 20``, which passed with the clamp deleted."""
        requests = stub_json_responses(monkeypatch, _search_response([]), provider=crossref)

        await crossref.search_works("some title", rows=requested)

        assert requests[0].url.params["rows"] == sent


# ---------------------------------------------------------------------------
# search_works opportunistic cache-warming
# ---------------------------------------------------------------------------


class TestSearchWorksCacheWarming:
    """A hit has the same shape as /works/{doi}, so caching it makes the
    follow-up get_work free. Mirrors arxiv.search_papers."""

    @pytest.mark.asyncio
    async def test_search_hits_warm_works_cache(self, monkeypatch):
        # Crossref occasionally returns items with no DOI: not fatal, not cached.
        items = [
            {"DOI": "10.1234/A", "title": ["A"], "type": "journal-article"},
            {"DOI": "10.5678/B", "title": ["B"], "type": "journal-article"},
            {"title": ["C — no DOI"], "type": "journal-article"},
        ]
        stub_json_responses(monkeypatch, _search_response(items), provider=crossref)

        result = await crossref.search_works("anything")

        assert cache.get(crossref.NAMESPACE, "works", "10.1234/a") == items[0]
        assert cache.get(crossref.NAMESPACE, "works", "10.5678/b") == items[1]
        assert result["items"] == items

    @pytest.mark.asyncio
    async def test_warmed_hit_makes_get_work_free(self, monkeypatch):
        """The headline claim: search then get_work costs one HTTP call."""
        item = {"DOI": "10.1234/A", "title": ["A"], "type": "journal-article"}
        requests = stub_json_responses(monkeypatch, _search_response([item]), provider=crossref)

        await crossref.search_works("anything")
        assert len(requests) == 1

        # Any spelling of the DOI resolves to the warmed key.
        work = await crossref.get_work("https://doi.org/10.1234/a")

        assert work == item
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_existing_cached_entry_not_clobbered(self, monkeypatch):
        """A sparse search hit must not overwrite a deliberately fetched record."""
        rich = {"DOI": "10.1234/A", "title": ["A"], "abstract": "<p>full</p>"}
        cache.put(crossref.NAMESPACE, "works", "10.1234/a", rich)

        sparse = {"DOI": "10.1234/A", "title": ["A"]}
        stub_json_responses(monkeypatch, _search_response([sparse]), provider=crossref)

        await crossref.search_works("anything")

        assert cache.get(crossref.NAMESPACE, "works", "10.1234/a") == rich


# ---------------------------------------------------------------------------
# search_works response-shape guards
# ---------------------------------------------------------------------------


class TestSearchWorksShapeGuards:
    """A wrong-shape 200 is an error, never an empty result set.

    A non-dict `message` fell through to `{"items": []}` — read as "no papers
    match", which ends the search. A non-dict *item* raised AttributeError out
    of the provider, in neither `_PARSE_ERRORS` nor `HTTPX_ERRORS`.
    """

    @pytest.mark.parametrize(
        "payload",
        [
            _BAD_JSON,
            None,
            5,
            "a string",
            [1, 2, 3],
            {"message": "not-an-object"},
            {"message": 5},
            {"message": None},
            {"message": ["a", "list"]},
            {"message": True},
            {"status": "ok"},
            {"message": {"total-results": 0}},
            *(
                _search_response(bad)
                for bad in ("abc", 5, {"DOI": "10.1/a"}, True, "", 0, {}, False)
            ),
            httpx.ReadTimeout("timed out"),
        ],
    )
    @pytest.mark.asyncio
    async def test_bad_shape_or_transport_error_is_retryable(self, monkeypatch, payload):
        stub_json_responses(monkeypatch, payload, provider=crossref)

        result = await crossref.search_works("some title")

        assert "error" in result
        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_an_empty_item_list_is_still_a_real_answer(self, monkeypatch):
        """The line the guard must not cross: a query that genuinely matched nothing."""
        stub_json_responses(monkeypatch, _search_response([], total=0), provider=crossref)

        result = await crossref.search_works("nothing matches this")

        assert result == {"items": [], "total_results": 0}

    @pytest.mark.parametrize("doi", [True, 5, ["10.1/a"], {"v": "10.1/a"}])
    @pytest.mark.asyncio
    async def test_a_non_string_doi_is_skipped_not_fatal(self, monkeypatch, doi):
        """Truthiness isn't enough: a non-string DOI reaches doinorm.normalize and
        raises AttributeError, caught by neither except clause."""
        good = {"DOI": "10.1234/A", "title": ["A"]}
        stub_json_responses(monkeypatch, _search_response([{"DOI": doi}, good]), provider=crossref)

        result = await crossref.search_works("some title")

        assert result["items"] == [{"DOI": doi}, good]
        assert cache.get(crossref.NAMESPACE, "works", "10.1234/a") == good

    @pytest.mark.asyncio
    async def test_non_dict_items_are_skipped_not_fatal(self, monkeypatch):
        """A partly-garbled list still yields its good hits, and warms only those."""
        good_a = {"DOI": "10.1234/A", "title": ["A"]}
        good_b = {"DOI": "10.5678/B", "title": ["B"]}
        stub_json_responses(
            monkeypatch,
            _search_response([good_a, None, "junk", 7, good_b], total=2),
            provider=crossref,
        )

        result = await crossref.search_works("some title")

        assert result == {"items": [good_a, good_b], "total_results": 2}
        assert cache.get(crossref.NAMESPACE, "works", "10.1234/a") == good_a
        assert cache.get(crossref.NAMESPACE, "works", "10.5678/b") == good_b


# ---------------------------------------------------------------------------
# Headers and client wiring
# ---------------------------------------------------------------------------


class TestBuildHeaders:
    def test_includes_mailto_when_configured(self, monkeypatch):
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        headers = crossref._build_headers()
        assert "mailto:test@example.com" in headers.get("User-Agent", "")

    def test_descriptive_ua_sent_without_mailto(self, monkeypatch):
        """This returned {}, so the default config went out as python-httpx/x.y
        while still requesting at the polite-pool rate."""
        monkeypatch.delenv("CROSSREF_MAILTO", raising=False)
        headers = crossref._build_headers()
        assert headers["User-Agent"].startswith("academic-tools-mcp/")
        assert "mailto:" not in headers["User-Agent"]

    def test_ua_advertises_a_real_project_url(self, monkeypatch):
        """The hand-rolled agent pointed at a URL that does not exist."""
        monkeypatch.delenv("CROSSREF_MAILTO", raising=False)
        assert (
            "github.com/hunter-heidenreich/academic-tools-mcp"
            in crossref._build_headers()["User-Agent"]
        )


class TestGetClientWiring:
    def test_bakes_in_namespace_headers_and_timeout(self, monkeypatch):
        """``get_client`` ignores kwargs after the first call per namespace, so
        these are configured here or nowhere."""
        captured = {}

        def fake_get_client(name, **kwargs):
            captured["name"] = name
            captured.update(kwargs)
            return object()

        monkeypatch.setattr(clients, "get_client", fake_get_client)

        crossref._get_client()

        assert captured["name"] == crossref.NAMESPACE
        assert captured["headers"]["User-Agent"].startswith("academic-tools-mcp/")
        assert captured["timeout"] == 30.0


class TestBuildParams:
    """Crossref meters the polite pool by address, so the User-Agent alone left us
    accounted anonymously even when a contact was configured."""

    @pytest.mark.parametrize(
        ("mailto", "expected"),
        [
            ("test@example.com", {"mailto": "test@example.com"}),
            ("mailto:test@example.com", {"mailto": "test@example.com"}),
            (None, {}),
            ("   ", {}),
            ("()", {}),
            ("mailto:", {}),
        ],
    )
    def test_mailto_param_normalization(self, monkeypatch, mailto, expected):
        if mailto is None:
            monkeypatch.delenv("CROSSREF_MAILTO", raising=False)
        else:
            monkeypatch.setenv("CROSSREF_MAILTO", mailto)
        assert crossref._build_params() == expected

    @pytest.mark.parametrize(
        ("call", "response", "extra_params"),
        [
            (lambda: crossref.get_work("10.1234/x"), _work_response(), {}),
            (
                lambda: crossref.search_works("attention is all you need"),
                _search_response([]),
                {"query.bibliographic": "attention is all you need"},
            ),
        ],
        ids=["get_work", "search_works"],
    )
    @pytest.mark.asyncio
    async def test_endpoints_send_mailto_on_the_wire(
        self, monkeypatch, call, response, extra_params
    ):
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        requests = stub_json_responses(monkeypatch, response, provider=crossref)

        await call()

        params = dict(requests[0].url.params)
        assert params["mailto"] == "test@example.com"
        for k, v in extra_params.items():
            assert params[k] == v


# ---------------------------------------------------------------------------
# Pool confirmation
# ---------------------------------------------------------------------------


def _tier(module=crossref):
    """The tier actually in force: ``(max_concurrent, singles gap, search gap)``."""
    return (
        module._throttle.max_concurrent,
        module._throttle.min_gap_seconds,
        module._search_gap.min_gap_seconds,
    )


class TestPoolConfirmation:
    """The rate we take must follow the identity Crossref *confirms* it received.

    The constants were resolved from config alone, so a mailto that never arrived —
    or one Crossref declined — still bought the polite tier's 10 req/sec and 3
    concurrent while the public pool served us at 5 and 1, earning a sustained 429.
    Crossref stamps every response with ``x-api-pool``; these pin that we start
    conservative and widen only on that stamp.
    """

    @pytest.fixture(autouse=True)
    def _public_tier(self):
        """Restore the starting tier; a promotion otherwise leaks into later tests."""
        crossref.reset_pool_tier()
        yield
        crossref.reset_pool_tier()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stamp", ["polite-single", "polite-multi", "polite", "Polite-Single"])
    async def test_a_confirmed_polite_pool_widens_every_gate(self, monkeypatch, stamp):
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        stub_json_responses(monkeypatch, _Resp(200, _work_response(), {"x-api-pool": stamp}))

        assert _tier() == (1, pytest.approx(0.2), pytest.approx(1.0))
        await crossref.get_work("10.1234/x")

        assert _tier() == (3, pytest.approx(0.1), pytest.approx(0.334))

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response_headers",
        [{"x-api-pool": "public"}, {"x-api-pool": "public-single"}, {}, None],
    )
    async def test_anything_but_a_polite_stamp_leaves_the_public_tier(
        self, monkeypatch, response_headers
    ):
        """A missing header is not a grant — ``net/stats`` leaves an unadvertised
        quota alone for the same reason."""
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        stub_json_responses(
            monkeypatch, _Resp(200, _work_response(), response_headers), provider=crossref
        )

        await crossref.get_work("10.1234/x")

        assert crossref._throttle.max_concurrent == 1
        assert crossref.in_confirmed_polite_pool() is False

    @pytest.mark.asyncio
    async def test_no_contact_means_no_promotion_whatever_crossref_says(self, monkeypatch):
        """Belt and braces: we cannot be in a pool we sent no address for, so a
        stray header must not widen an anonymous client."""
        monkeypatch.delenv("CROSSREF_MAILTO", raising=False)
        stub_json_responses(
            monkeypatch, _Resp(200, _work_response(), {"x-api-pool": "polite"}), provider=crossref
        )

        await crossref.get_work("10.1234/x")

        assert crossref._throttle.max_concurrent == 1

    @pytest.mark.asyncio
    async def test_promotion_happens_once(self, monkeypatch):
        """``Semaphore.release`` adds a permit per call, so a re-run would widen
        concurrency without bound."""
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        stub_json_responses(
            monkeypatch,
            _Resp(200, _work_response("10.1234/a"), {"x-api-pool": "polite"}),
            provider=crossref,
        )

        await crossref.get_work("10.1234/a")
        await crossref.get_work("10.1234/b")
        await crossref.get_work("10.1234/c")

        assert crossref._throttle.max_concurrent == 3

    @pytest.mark.asyncio
    async def test_a_search_response_confirms_it_too(self, monkeypatch):
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        stub_json_responses(
            monkeypatch,
            _Resp(200, _search_response([]), {"x-api-pool": "polite"}),
            provider=crossref,
        )

        await crossref.search_works("anything")

        assert crossref.in_confirmed_polite_pool() is True

    @pytest.mark.asyncio
    async def test_reset_pool_tier_restores_the_public_policy(self, monkeypatch):
        """The conftest seam. Without it a promotion is the starting tier of every
        later test, and the suite goes order-dependent."""
        monkeypatch.setenv("CROSSREF_MAILTO", "test@example.com")
        stub_json_responses(
            monkeypatch, _Resp(200, _work_response(), {"x-api-pool": "polite"}), provider=crossref
        )
        await crossref.get_work("10.1234/x")

        crossref.reset_pool_tier()

        assert _tier() == (1, pytest.approx(0.2), pytest.approx(1.0))
        assert crossref.in_confirmed_polite_pool() is False
        assert crossref._throttle._sem._value == 1


# ---------------------------------------------------------------------------
# DOI path encoding and 404 / agency probing
# ---------------------------------------------------------------------------


class TestGetWorkDoiEncoding:
    @pytest.mark.parametrize(
        ("doi", "expected_suffix"),
        [
            ("10.1234/foo#bar", "/works/10.1234/foo%23bar"),
            ("10.1038/nature12373", "/works/10.1038/nature12373"),
            ("10.1234/%2E%2E", "/works/10.1234/%252E%252E"),
        ],
        ids=["hash-encoded", "slash-preserved", "escaped-dot-segment"],
    )
    @pytest.mark.asyncio
    async def test_doi_path_encoding(self, monkeypatch, doi, expected_suffix):
        requests = stub_json_responses(monkeypatch, _work_response(doi), provider=crossref)

        result = await crossref.get_work(doi)

        assert "error" not in result
        assert len(requests) == 1
        path = urlsplit(str(requests[0].url)).path
        assert "#" not in path
        assert path.endswith(expected_suffix)


class TestGetWorkNotFound:
    """The one branch writing a durable negative entry, and the only one that
    can carry `not_found` — the flag tools/graph.py forwards so an agent can
    tell "Crossref lacks this DOI" from "Crossref was briefly unreachable"."""

    @pytest.mark.asyncio
    async def test_404_is_negative_cached_and_keyed_canonically(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _Resp(404, {}), provider=crossref)

        first = await crossref.get_work("10.1234/MISSING")
        second = await crossref.get_work("https://doi.org/10.1234/missing")

        assert first["not_found"] is True
        assert "retryable" not in first  # definitive
        assert second["not_found"] is True
        # The miss costs a second request to name the registering agency; the
        # negative entry carries the answer, so the repeat costs nothing.
        assert len(requests) == 2


def _agency_response(agency_id, label=None):
    """A minimal valid Crossref /works/{doi}/agency response."""
    return {
        "message": {"DOI": "10.1234/x", "agency": {"id": agency_id, "label": label or agency_id}}
    }


class TestGetAgency:
    """Which registrar minted a DOI — the difference between "Crossref hasn't
    indexed this yet" and "this is a dataset nothing here will ever index"."""

    @pytest.mark.asyncio
    async def test_returns_the_agency_object(self, monkeypatch):
        stub_json_responses(
            monkeypatch, _agency_response("datacite", "DataCite"), provider=crossref
        )

        assert await crossref.get_agency("10.5281/zenodo.1") == {
            "id": "datacite",
            "label": "DataCite",
        }


class TestNotFoundNamesTheRegistrar:
    """A DataCite DOI — a dataset, a Zenodo record, software — used to read as an
    ordinary Crossref miss, sending an agent back to retry a DOI no client here
    will ever answer."""

    @pytest.mark.parametrize(
        ("doi", "agency_resp", "expected_error", "contains"),
        [
            ("10.5281/zenodo.1", _agency_response("datacite", "DataCite"), None, "DataCite"),
            (
                "10.1234/notyet",
                _agency_response("crossref", "Crossref"),
                "No work found on Crossref for DOI: 10.1234/notyet",
                None,
            ),
            (
                "10.1234/missing",
                _Resp(500, {}),
                "No work found on Crossref for DOI: 10.1234/missing",
                None,
            ),
        ],
        ids=["datacite-named", "crossref-plain", "probe-500-degrades-plain"],
    )
    @pytest.mark.asyncio
    async def test_not_found_registrar_probe(
        self, monkeypatch, doi, agency_resp, expected_error, contains
    ):
        stub_json_responses(monkeypatch, _Resp(404, {}), agency_resp, provider=crossref)

        result = await crossref.get_work(doi)

        assert result["not_found"] is True
        assert "retryable" not in result
        if expected_error is not None:
            assert result["error"] == expected_error
        if contains is not None:
            assert contains in result["error"]


# ---------------------------------------------------------------------------
# Search pacing — the second-tier gate
# ---------------------------------------------------------------------------


class TestSearchPacing:
    """Crossref limits search far more tightly than singles. The only prior
    assertion compared the two constants, so swapping the call for
    ``_throttled_get`` left the suite green and the limit unenforced."""

    @pytest.mark.asyncio
    async def test_search_uses_the_search_gate_and_get_work_does_not(self, monkeypatch):
        stub_json_responses(monkeypatch, _search_response([]), _work_response(), provider=crossref)

        calls: list[str] = []
        real_search = crossref._throttled_search_get
        real_get = crossref._throttled_get

        async def spy_search(url, **kwargs):
            calls.append("search")
            return await real_search(url, **kwargs)

        async def spy_get(url, **kwargs):
            calls.append("single")
            return await real_get(url, **kwargs)

        monkeypatch.setattr(crossref, "_throttled_search_get", spy_search)
        monkeypatch.setattr(crossref, "_throttled_get", spy_get)

        await crossref.search_works("some title")
        await crossref.get_work("10.1234/x")

        # A search rides both gates; a singleton lookup must never record "search".
        assert calls[0] == "search"
        assert "search" not in calls[1:]

    @pytest.mark.asyncio
    async def test_the_first_search_does_not_wait(self, monkeypatch):
        """A fresh gap has no last start, so nothing to wait out."""
        stub_json_responses(monkeypatch, _search_response([]), provider=crossref)
        monkeypatch.setattr(crossref._search_gap, "min_gap_seconds", 30.0)
        crossref._search_gap.reset()

        started = asyncio.get_running_loop().time()
        await crossref.search_works("some title")

        assert asyncio.get_running_loop().time() - started < 1.0

    @pytest.mark.asyncio
    async def test_a_second_search_waits_out_the_gap(self, monkeypatch):
        gap = 0.05
        stub_json_responses(monkeypatch, _search_response([]), provider=crossref)
        monkeypatch.setattr(crossref._search_gap, "min_gap_seconds", gap)
        crossref._search_gap.reset()

        started = asyncio.get_running_loop().time()
        await crossref.search_works("first")
        await crossref.search_works("second")

        assert asyncio.get_running_loop().time() - started >= gap

    def test_the_search_gap_is_reachable_from_the_reset_seam(self):
        """conftest rebuilds the loop-bound lock through the package-wide scan.

        The wrapper this gap once exposed for that is gone; what has to hold now is
        that the scan finds the gap at all. `SubGap.reset` itself is pinned in
        tests/net/test_throttle.py.
        """
        assert any(gate is crossref._search_gap for gate in stats.pacers())
