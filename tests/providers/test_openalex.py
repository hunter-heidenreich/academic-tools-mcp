"""Unit tests for ``providers/openalex.py``."""

import asyncio
from typing import Any, ClassVar
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from academic_tools_mcp.net import stats
from academic_tools_mcp.providers import openalex
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON as _BAD_JSON,
    Resp as _Resp,
    stub_json_responses,
    stub_no_network,
    stub_transport,
)
from tests.helpers.provider_fakes import make_openalex_work, stub_async_fail

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _work_response(doi="10.1234/x", **overrides):
    """Minimal OpenAlex work dict built via ``make_openalex_work``."""
    return make_openalex_work(doi=f"https://doi.org/{doi}", **overrides)


_work = _work_response


def _stub_filter_echo(monkeypatch, *, known=None):
    """Answer any ``/works?filter=doi:a|b`` with a work per requested DOI."""

    def handler(request: httpx.Request) -> httpx.Response:
        raw = parse_qs(request.url.query.decode())["filter"][0]
        asked = raw.removeprefix("doi:").split("|")
        results = [_work(d) for d in asked if known is None or d in known]
        return httpx.Response(200, json={"meta": {"count": len(results)}, "results": results})

    return stub_transport(monkeypatch, handler, provider=openalex)


def _author_response(author_id="A1"):
    """A minimal valid OpenAlex author object."""
    return {"id": f"https://openalex.org/{author_id}", "display_name": "Jane Doe"}


def _path_of(request: httpx.Request) -> str:
    """The raw (still percent-encoded) path of a captured request."""
    return urlsplit(str(request.url)).path


# ---------------------------------------------------------------------------
# Params and headers
# ---------------------------------------------------------------------------


class TestBuildParams:
    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ({}, {}),
            ({"OPENALEX_API_KEY": "k1"}, {"api_key": "k1"}),
            # OpenAlex retired `mailto` with the polite pool; only the key is metered.
            ({"OPENALEX_MAILTO": "a@b.example"}, {}),
            ({"OPENALEX_API_KEY": "k1", "OPENALEX_MAILTO": "a@b.example"}, {"api_key": "k1"}),
            ({"OPENALEX_API_KEY": "   "}, {}),
        ],
    )
    def test_query_params(self, monkeypatch, env, expected):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert openalex._build_params() == expected

    def test_the_contact_still_reaches_the_user_agent(self, monkeypatch):
        """Dropping the parameter must not drop the contact OpenAlex asks clients to send."""
        monkeypatch.setenv("OPENALEX_MAILTO", "a@b.example")
        assert "a@b.example" in openalex._build_headers()["User-Agent"]


# ---------------------------------------------------------------------------
# Singleton entity lookups (get_work, get_author)
# ---------------------------------------------------------------------------


class TestEntityLookupContract:
    @pytest.mark.asyncio
    async def test_other_4xx_is_unflagged_and_uncached(self, monkeypatch):
        """`http.error_dict` leaves a non-retryable 4xx unflagged rather than
        ``retryable: False``; it must still not negative-cache."""
        stub_json_responses(monkeypatch, _Resp(403, {"message": "nope"}), provider=openalex)

        result = await openalex.get_work("10.1234/x")

        assert "retryable" not in result
        assert result.get("not_found") is None
        assert cache.get_negative(openalex.NAMESPACE, "works", "10.1234/x") is None

    @pytest.mark.asyncio
    async def test_a_work_and_an_author_do_not_share_a_single_flight_slot(self, monkeypatch):
        """One ``SingleFlight`` serves both entities, so the key must be
        tuple-namespaced or an id spelled the same collapses into one fetch."""
        requests = stub_json_responses(
            monkeypatch, _work(), _author_response(), slow=True, provider=openalex
        )

        await asyncio.gather(openalex.get_work("A123"), openalex.get_author("A123"))

        assert len(requests) == 2


class TestGetWorkDoiEncoding:
    @pytest.mark.asyncio
    async def test_encodes_special_chars_in_doi(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _work("10.1234/foo#bar"), provider=openalex)

        await openalex.get_work("10.1234/foo#bar")

        path = _path_of(requests[0])
        assert "%23" in path
        assert "#" not in path

    @pytest.mark.asyncio
    async def test_preserves_slash_in_doi(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _work("10.1038/nature12373"), provider=openalex)

        await openalex.get_work("10.1038/nature12373")

        assert _path_of(requests[0]) == "/works/doi:10.1038/nature12373"

    @pytest.mark.asyncio
    async def test_fetches_and_caches_work_id_without_doi_prefix(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch,
            {"id": "https://openalex.org/W4312223440", "doi": None, "title": "DOI-less Work"},
            provider=openalex,
        )

        first = await openalex.get_work("https://openalex.org/W4312223440")
        second = await openalex.get_work("W4312223440")

        assert _path_of(requests[0]) == "/works/w4312223440"
        assert len(requests) == 1
        assert first["title"] == "DOI-less Work"
        assert second["title"] == "DOI-less Work"
        assert cache.get(openalex.NAMESPACE, "works", "w4312223440", max_age_seconds=3600)


class TestGetAuthorIdEncoding:
    @pytest.mark.asyncio
    async def test_encodes_reserved_characters(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _author_response(), provider=openalex)

        await openalex.get_author("A1#x y")

        path = _path_of(requests[0])
        assert "#" not in path
        assert "%23" in path and "%20" in path

    @pytest.mark.parametrize(
        "spelling",
        [
            "https://orcid.org/0000-0001-6187-6610",
            "orcid:0000-0001-6187-6610",
            "0000-0001-6187-6610",
        ],
    )
    @pytest.mark.asyncio
    async def test_an_orcid_is_requested_with_the_prefix_openalex_resolves(
        self, monkeypatch, spelling
    ):
        """A bare ORCID 404s upstream; `orcid:` is the form that resolves."""
        requests = stub_json_responses(monkeypatch, _author_response(), provider=openalex)

        await openalex.get_author(spelling)

        assert _path_of(requests[0]) == "/authors/orcid:0000-0001-6187-6610"

    @pytest.mark.asyncio
    async def test_an_openalex_id_takes_no_prefix(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _author_response(), provider=openalex)

        await openalex.get_author("A5023888391")

        assert _path_of(requests[0]) == "/authors/A5023888391"


# ---------------------------------------------------------------------------
# get_works_batch
# ---------------------------------------------------------------------------


class TestGetWorksBatch:
    @pytest.mark.asyncio
    async def test_empty_input(self, monkeypatch):
        stub_no_network(monkeypatch, provider=openalex)
        assert await openalex.get_works_batch([]) == {}

    @pytest.mark.asyncio
    async def test_serves_cached_without_http(self, monkeypatch):
        canonicals = ["10.1/x", "10.2/y"]
        for c in canonicals:
            cache.put("openalex", "works", c, {"id": c, "title": f"work {c}"})
        stub_no_network(monkeypatch, provider=openalex)

        out = await openalex.get_works_batch(canonicals)

        assert set(out) == set(canonicals)
        assert out["10.1/x"]["title"] == "work 10.1/x"

    @pytest.mark.asyncio
    async def test_serves_a_negative_hit_without_http(self, monkeypatch):
        cache.put_negative(
            "openalex", "works", "10.1/gone", {"error": "No work found", "not_found": True}
        )
        stub_no_network(monkeypatch, provider=openalex)

        out = await openalex.get_works_batch(["10.1/gone"])

        assert out["10.1/gone"]["not_found"] is True

    @pytest.mark.asyncio
    async def test_fetches_misses_in_one_batch_and_warms_the_singleton_cache(self, monkeypatch):
        requests = _stub_filter_echo(monkeypatch)

        out = await openalex.get_works_batch(["10.1/a", "10.2/b"])

        assert len(requests) == 1
        filter_param = parse_qs(requests[0].url.query.decode())["filter"][0]
        assert filter_param == "doi:10.1/a|10.2/b"
        assert out["10.1/a"]["title"] == "A Work"
        assert cache.get("openalex", "works", "10.1/a") is not None
        assert cache.get("openalex", "works", "10.2/b") is not None

    @pytest.mark.asyncio
    async def test_dedupes_input_and_keys_in_input_order(self, monkeypatch):
        requests = _stub_filter_echo(monkeypatch)

        out = await openalex.get_works_batch(["10.2/y", "10.1/x", "10.1/x", "10.1/X"])

        assert len(requests) == 1
        assert list(out) == ["10.2/y", "10.1/x"]

    @pytest.mark.asyncio
    async def test_force_refresh_drops_cached_first(self, monkeypatch):
        cache.put("openalex", "works", "10.1/x", {"id": "old"})
        _stub_filter_echo(monkeypatch)

        out = await openalex.get_works_batch(["10.1/x"], force_refresh=True)

        assert out["10.1/x"]["id"] == "https://openalex.org/W1"

    @pytest.mark.asyncio
    async def test_http_doi_is_matched_not_negative_cached(self, monkeypatch):
        stub_json_responses(
            monkeypatch,
            {"meta": {"count": 1}, "results": [_work("10.1234/x")]},
            provider=openalex,
        )

        result = await openalex.get_works_batch(["http://doi.org/10.1234/x"])

        assert list(result) == ["10.1234/x"]
        assert result["10.1234/x"].get("id") == "https://openalex.org/W1"

    @pytest.mark.asyncio
    async def test_books_one_cache_miss_per_upstream_doi(self, monkeypatch):
        stats.reset()
        cache.put("openalex", "works", "10.1/warm", {"id": "W0"})
        _stub_filter_echo(monkeypatch)

        await openalex.get_works_batch(["10.1/warm", "10.1/a", "10.2/b"])

        row = stats.snapshot()["providers"]["openalex"]
        assert row["cache_misses"] == 2
        assert row["cache_hits"] == 1


class TestGetWorksBatchChunking:
    """It chunks the *misses*, not the argument — so a warm cache exercises
    nothing, and the boundary is ``_BATCH_CHUNK_SIZE`` cache misses."""

    @pytest.mark.parametrize(
        ("total", "warm", "expected_requests"),
        [
            (openalex._BATCH_CHUNK_SIZE, 0, 1),
            (openalex._BATCH_CHUNK_SIZE + 1, 0, 2),
            (openalex._BATCH_CHUNK_SIZE + 10, openalex._BATCH_CHUNK_SIZE + 9, 1),
        ],
        ids=["at-chunk-size", "one-past-chunk-size", "warm-cache-shrinks-chunks"],
    )
    @pytest.mark.asyncio
    async def test_chunking_tracks_cache_misses(self, monkeypatch, total, warm, expected_requests):
        dois = [f"10.1/{i}" for i in range(total)]
        for c in dois[:warm]:
            cache.put("openalex", "works", c, {"id": c})
        requests = _stub_filter_echo(monkeypatch)

        out = await openalex.get_works_batch(dois)

        assert len(requests) == expected_requests
        assert len(out) == len(dois)
        assert all("error" not in v for v in out.values())


class TestGetWorksBatchUnsafeDois:
    """A DOI carrying an OpenAlex filter metacharacter ('|' = OR, ',' = AND)
    would corrupt the OR-joined filter and silently shift which records
    resolve, so it is resolved through the singleton path endpoint instead."""

    @pytest.mark.parametrize("unsafe", ["10.1234/a|b", "10.1234/a,b"])
    @pytest.mark.asyncio
    async def test_resolved_individually_and_kept_out_of_the_filter(self, monkeypatch, unsafe):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/works":
                return httpx.Response(
                    200, json={"meta": {"count": 1}, "results": [_work("10.1234/normal")]}
                )
            return httpx.Response(200, json=_work(unsafe))

        requests = stub_transport(monkeypatch, handler, provider=openalex)

        result = await openalex.get_works_batch(["10.1234/normal", unsafe])

        assert "error" not in result["10.1234/normal"]
        assert "error" not in result[unsafe]
        singleton = next(r for r in requests if r.url.path != "/works")
        assert unsafe.rsplit("/", 1)[1] not in _path_of(singleton)
        filters = [
            parse_qs(r.url.query.decode()).get("filter", [""])[0]
            for r in requests
            if r.url.path == "/works"
        ]
        assert all(unsafe not in f for f in filters)

    @pytest.mark.asyncio
    async def test_several_unsafe_dois_stay_aligned_with_their_results(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/works":
                raw = parse_qs(request.url.query.decode())["filter"][0]
                asked = raw.removeprefix("doi:").split("|")
                return httpx.Response(
                    200,
                    json={
                        "meta": {"count": len(asked)},
                        "results": [_work(d) for d in asked],
                    },
                )
            doi = _path_of(request).removeprefix("/works/doi:")
            return httpx.Response(200, json={"id": f"W-{unquote(doi)}", "doi": unquote(doi)})

        stub_transport(monkeypatch, handler, provider=openalex)

        dois = ["10.1/a|1", "10.1/safe1", "10.1/b,2", "10.1/safe2"]
        out = await openalex.get_works_batch(dois)

        assert out["10.1/a|1"]["id"] == "W-10.1/a|1"
        assert out["10.1/b,2"]["id"] == "W-10.1/b,2"
        assert list(out) == dois


class TestBatchNegativeCaching:
    """A DOI missing from a batch response is only "not found" if the response
    actually accounted for everything it returned."""

    @pytest.mark.asyncio
    async def test_clean_miss_is_negative_cached(self, monkeypatch):
        stub_json_responses(
            monkeypatch,
            {"meta": {"count": 1}, "results": [_work("10.1234/found")]},
            provider=openalex,
        )

        out = await openalex.get_works_batch(["10.1234/found", "10.1234/missing"])

        missing = out["10.1234/missing"]
        assert missing["not_found"] is True
        assert cache.get_negative("openalex", "works", "10.1234/missing") is not None

    @pytest.mark.parametrize(
        ("asked", "body", "missing_key", "extra_cached"),
        [
            (
                ["10.1234/asked"],
                {"meta": {"count": 1}, "results": [_work("10.1234/something-else")]},
                "10.1234/asked",
                "10.1234/something-else",
            ),
            (
                ["10.1234/a", "10.1234/b"],
                {"meta": {"count": 9}, "results": [_work("10.1234/a")]},
                "10.1234/b",
                None,
            ),
            *(
                (
                    ["10.1234/found", "10.1234/missing"],
                    {"meta": {"count": 2}, "results": [_work("10.1234/found"), bad]},
                    "10.1234/missing",
                    None,
                )
                for bad in (
                    "not-a-dict",
                    {"id": "W9"},
                    {"id": "W9", "doi": None},
                    {"id": "W9", "doi": 42},
                    {"id": "W9", "doi": ""},
                )
            ),
        ],
        ids=[
            "unmatched-doi",
            "truncated-count",
            "non-dict",
            "no-doi",
            "null-doi",
            "non-str-doi",
            "empty-doi",
        ],
    )
    @pytest.mark.asyncio
    async def test_untrustworthy_batch_blocks_negative_caching(
        self, monkeypatch, asked, body, missing_key, extra_cached
    ):
        stub_json_responses(monkeypatch, body, provider=openalex)

        out = await openalex.get_works_batch(asked)

        assert out[missing_key].get("not_found") is None
        assert out[missing_key]["retryable"] is True
        assert cache.get_negative("openalex", "works", missing_key) is None
        if extra_cached is not None:
            assert cache.get("openalex", "works", extra_cached) is not None

    @pytest.mark.parametrize(
        "body",
        [
            {"meta": {"count": 1}, "results": {"not": "a list"}},
            {},
            {"meta": {"count": 0}},
            {"results": {}},
            {"results": ""},
            {"results": 0},
            {"results": False},
        ],
        ids=[
            "non-list-results",
            "empty-body",
            "no-results-key",
            "empty-dict",
            "empty-string",
            "zero",
            "false",
        ],
    )
    @pytest.mark.asyncio
    async def test_a_wrong_shape_is_a_parse_error_not_an_empty_page(self, monkeypatch, body):
        stub_json_responses(monkeypatch, body, provider=openalex)

        out = await openalex.get_works_batch(["10.1234/a", "10.1234/b"])

        assert all(v["retryable"] is True for v in out.values()), out
        assert all("not_found" not in v for v in out.values()), out
        assert cache.get_negative("openalex", "works", "10.1234/a") is None
        assert cache.get_negative("openalex", "works", "10.1234/b") is None

    @pytest.mark.asyncio
    async def test_a_non_dict_meta_does_not_crash_the_truncation_check(self, monkeypatch):
        stub_json_responses(
            monkeypatch,
            {"meta": "nope", "results": [_work("10.1234/a")]},
            provider=openalex,
        )

        out = await openalex.get_works_batch(["10.1234/a", "10.1234/b"])

        assert out["10.1234/b"]["not_found"] is True

    @pytest.mark.parametrize("bad_count", [True, False, -1, "many", None])
    @pytest.mark.asyncio
    async def test_bool_or_negative_meta_count_is_ignored_in_batch_and_search(
        self, monkeypatch, bad_count
    ):
        stub_json_responses(
            monkeypatch,
            {"meta": {"count": bad_count}, "results": []},
            {"meta": {"count": bad_count}, "results": [_work("10.1234/a")]},
            {"meta": {"count": bad_count}, "results": [_author_response()]},
            {"meta": {"count": bad_count}, "results": [{"id": "https://openalex.org/I1"}]},
            provider=openalex,
        )

        batch_out = await openalex.get_works_batch(["10.1234/missing"])
        assert batch_out["10.1234/missing"].get("not_found") is True

        assert (await openalex.search_works("q"))["total_results"] is None
        assert (await openalex.search_authors("q"))["total_results"] is None
        assert (await openalex.autocomplete("q"))["total_results"] is None


class TestBatchErrorDictsAreNotAliased:
    @pytest.mark.parametrize(
        "failure",
        [_BAD_JSON, httpx.ConnectError("boom"), []],
        ids=["parse-error", "transport-error", "non-dict"],
    )
    @pytest.mark.asyncio
    async def test_chunk_failures_yield_independent_dicts(self, monkeypatch, failure):
        stub_json_responses(monkeypatch, failure, provider=openalex)

        out = await openalex.get_works_batch(["10.1234/a", "10.1234/b"])

        assert out["10.1234/a"] is not out["10.1234/b"]
        out["10.1234/a"]["suggestion"] = "mine"
        assert "suggestion" not in out["10.1234/b"]


class TestBatchSingleFlight:
    """Overlapping concurrent batches must coalesce into one HTTP call."""

    @pytest.mark.parametrize(
        ("first", "second"),
        [
            (["10.1234/x", "10.1234/y"], ["10.1234/x", "10.1234/y"]),
            (["10.1234/x", "10.1234/y"], ["10.1234/y", "10.1234/x"]),
        ],
        ids=["identical", "reordered"],
    )
    @pytest.mark.asyncio
    async def test_concurrent_batches_coalesce_into_one_request(self, monkeypatch, first, second):
        requests = stub_json_responses(
            monkeypatch,
            {"meta": {"count": 1}, "results": [_work("10.1234/x")]},
            slow=True,
            provider=openalex,
        )

        await asyncio.gather(openalex.get_works_batch(first), openalex.get_works_batch(second))

        assert len(requests) == 1


# ---------------------------------------------------------------------------
# Work-mapping resolution (PMID, OpenAlex work ID, PMCID)
# ---------------------------------------------------------------------------


class TestResolveWorkMapping:
    @pytest.mark.parametrize(
        ("resolve_fn", "raw_id", "expected_path", "entity", "cache_key"),
        [
            (openalex.resolve_pmid, "pmid:20079334", "/works/pmid:20079334", "pmids", "20079334"),
            (
                openalex.resolve_work_id,
                "openalex:W4312223440",
                "/works/w4312223440",
                "work_ids",
                "w4312223440",
            ),
            (
                openalex.resolve_pmcid,
                "pmc:1762313",
                "/works/pmcid:PMC1762313",
                "pmcids",
                "pmc1762313",
            ),
        ],
        ids=["pmid", "work_id", "pmcid"],
    )
    @pytest.mark.asyncio
    async def test_returns_doi_hits_expected_path_and_warms_caches(
        self, monkeypatch, resolve_fn, raw_id, expected_path, entity, cache_key
    ):
        requests = stub_json_responses(monkeypatch, _work("10.1234/x"), provider=openalex)

        resolved = await resolve_fn(raw_id)
        expected = {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W1"}
        assert resolved == expected
        assert _path_of(requests[0]) == expected_path

        work = await openalex.get_work("10.1234/x")
        assert work["id"] == "https://openalex.org/W1"
        assert len(requests) == 1
        assert cache.get(openalex.NAMESPACE, entity, cache_key, max_age_seconds=3600) == expected

    @pytest.mark.parametrize(
        ("resolve_fn", "raw_id"),
        [(openalex.resolve_pmid, "20079334"), (openalex.resolve_work_id, "W4312223440")],
        ids=["pmid", "work_id"],
    )
    @pytest.mark.asyncio
    async def test_work_without_a_doi_resolves_to_a_null_doi(self, monkeypatch, resolve_fn, raw_id):
        stub_json_responses(
            monkeypatch, {"id": "https://openalex.org/W9", "doi": None}, provider=openalex
        )

        assert await resolve_fn(raw_id) == {"doi": None, "openalex_id": "https://openalex.org/W9"}

    @pytest.mark.asyncio
    async def test_the_pmid_and_work_id_entities_are_two_in_flight_slots(self, monkeypatch):
        requests = stub_json_responses(monkeypatch, _work(), slow=True, provider=openalex)

        await asyncio.gather(
            openalex.resolve_pmid("pmid:20079334"),
            openalex.resolve_work_id("W4312223440"),
        )

        assert {r.url.path for r in requests} == {"/works/pmid:20079334", "/works/w4312223440"}


# ---------------------------------------------------------------------------
# Search (shared contract + endpoint-specific behavior)
# ---------------------------------------------------------------------------


class TestSearchSharedContract:
    @pytest.mark.parametrize(
        "search_fn", [openalex.search_works, openalex.search_authors], ids=["works", "authors"]
    )
    @pytest.mark.parametrize(
        "payload",
        [
            _BAD_JSON,
            [],
            "not a dict",
            {"meta": {"count": 1}},
            {"meta": {"count": 1}, "results": "not a list"},
            {"results": None},
        ],
    )
    @pytest.mark.asyncio
    async def test_a_wrong_shape_is_an_error_not_zero_results(
        self, monkeypatch, search_fn, payload
    ):
        stub_json_responses(monkeypatch, payload, provider=openalex)

        result = await search_fn("q")

        assert "error" in result
        assert "items" not in result

    @pytest.mark.parametrize(
        "search_fn", [openalex.search_works, openalex.search_authors], ids=["works", "authors"]
    )
    @pytest.mark.asyncio
    async def test_http_failure_carries_the_shared_error_contract(self, monkeypatch, search_fn):
        stub_json_responses(monkeypatch, _Resp(503), provider=openalex)

        result = await search_fn("q")

        assert "error" in result
        assert result.get("retryable") is True

    @pytest.mark.parametrize(
        ("search_fn", "item"),
        [
            (openalex.search_works, _work()),
            (openalex.search_authors, _author_response()),
        ],
        ids=["works", "authors"],
    )
    @pytest.mark.asyncio
    async def test_a_search_is_never_cached(self, monkeypatch, search_fn, item):
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 1}, "results": [item]}, provider=openalex
        )

        await search_fn("q")
        await search_fn("q")

        assert len(requests) == 2

    @pytest.mark.parametrize(
        ("search_fn", "item"),
        [
            (openalex.search_works, _work("10.1234/a")),
            (openalex.search_authors, _author_response()),
            (openalex.autocomplete, {"id": "https://openalex.org/I1"}),
        ],
        ids=["works", "authors", "autocomplete"],
    )
    @pytest.mark.asyncio
    async def test_non_dict_rows_dropped_and_missing_count_is_none(
        self, monkeypatch, search_fn, item
    ):
        stub_json_responses(
            monkeypatch,
            {"meta": {"count": "many"}, "results": ["nope", None, item]},
            provider=openalex,
        )

        result = await search_fn("q")

        assert result["items"] == [item]
        assert result["total_results"] is None

    @pytest.mark.parametrize(
        "search_fn", [openalex.search_works, openalex.search_authors], ids=["works", "authors"]
    )
    @pytest.mark.parametrize(
        ("rows", "expected"),
        [
            (-5, "1"),
            (0, "1"),
            (1, "1"),
            (openalex.MAX_SEARCH_RESULTS, str(openalex.MAX_SEARCH_RESULTS)),
            (999, str(openalex.MAX_SEARCH_RESULTS)),
        ],
    )
    @pytest.mark.asyncio
    async def test_rows_clamped_to_bounds(self, monkeypatch, search_fn, rows, expected):
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex
        )

        await search_fn("q", rows=rows)

        assert parse_qs(requests[0].url.query.decode())["per-page"] == [expected]


class TestSearchWorks:
    @pytest.mark.asyncio
    async def test_returns_items_and_warms_cache_for_get_work(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch,
            {"meta": {"count": 4242}, "results": [_work("10.1234/MiXeD")]},
            provider=openalex,
        )

        result = await openalex.search_works("attention")

        assert result["total_results"] == 4242
        assert [w["doi"] for w in result["items"]] == ["https://doi.org/10.1234/MiXeD"]
        work = await openalex.get_work("10.1234/mixed")
        assert work["id"] == "https://openalex.org/W1"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_sends_query_year_filter_and_no_select(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex
        )

        await openalex.search_works("deep learning", year=2020)
        await openalex.search_works("q")

        p1 = parse_qs(requests[0].url.query.decode())
        assert p1["search"] == ["deep learning"]
        assert p1["filter"] == ["publication_year:2020"]
        assert "select" not in p1
        assert "filter" not in parse_qs(requests[1].url.query.decode())

    @pytest.mark.asyncio
    async def test_a_hit_without_a_doi_warms_under_its_canonical_work_id(self, monkeypatch):
        stub_json_responses(
            monkeypatch,
            {
                "meta": {"count": 1},
                "results": [{"id": "https://openalex.org/W4312223440", "doi": None}],
            },
            provider=openalex,
        )

        result = await openalex.search_works("q")

        assert len(result["items"]) == 1
        assert cache.get(openalex.NAMESPACE, "works", "w4312223440", max_age_seconds=3600)


class TestSearchAuthors:
    @pytest.mark.asyncio
    async def test_returns_items_hits_authors_path_and_warms_cache(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch,
            {"meta": {"count": 91}, "results": [_author_response("A5086198262")]},
            provider=openalex,
        )

        result = await openalex.search_authors("Jane Doe")

        assert _path_of(requests[0]) == "/authors"
        params = parse_qs(requests[0].url.query.decode())
        assert params["search"] == ["Jane Doe"]
        assert "filter" not in params
        assert "select" not in params
        assert result["total_results"] == 91
        assert [a["display_name"] for a in result["items"]] == ["Jane Doe"]

        author = await openalex.get_author("A5086198262")
        assert author["display_name"] == "Jane Doe"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_no_matches_is_an_empty_list_not_an_error(self, monkeypatch):
        stub_json_responses(monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex)

        assert await openalex.search_authors("zzzqqqxxnotanauthor") == {
            "items": [],
            "total_results": 0,
        }

    @pytest.mark.parametrize(
        "bad_id", [None, 42, "", "   "], ids=["missing", "not-a-str", "empty", "blank"]
    )
    @pytest.mark.asyncio
    async def test_a_record_without_a_usable_id_is_skipped_not_raised_on(self, monkeypatch, bad_id):
        record = {**_author_response(), "id": bad_id}
        if bad_id is None:
            del record["id"]
        stub_json_responses(
            monkeypatch, {"meta": {"count": 1}, "results": [record]}, provider=openalex
        )

        result = await openalex.search_authors("q")

        assert result["items"] == [record]


# ---------------------------------------------------------------------------
# Search gate & credit metering
# ---------------------------------------------------------------------------


class TestSearchGate:
    """Only `search=` queries pay the search gap; the cheap call classes must not."""

    @pytest.mark.asyncio
    async def test_search_passes_the_gate_and_get_work_does_not(self, monkeypatch):
        stub_json_responses(monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex)
        calls: list[str] = []

        plain = openalex._throttled_get

        async def spy_search(url, **kwargs):
            calls.append("search")
            return await plain(url, **kwargs)

        async def spy_plain(url, **kwargs):
            calls.append("plain")
            return await plain(url, **kwargs)

        monkeypatch.setattr(openalex, "_throttled_search_get", spy_search)
        monkeypatch.setattr(openalex, "_throttled_get", spy_plain)

        await openalex.search_works("attention")
        assert calls == ["search"]

        await openalex.get_work("10.1234/a")
        assert calls[1:] == ["plain"]

    @pytest.mark.parametrize(
        "call",
        [
            lambda: openalex.get_works_batch(["10.1234/a", "10.1234/b"]),
            lambda: openalex.autocomplete("attention"),
        ],
        ids=["batch", "autocomplete"],
    )
    @pytest.mark.asyncio
    async def test_cheap_endpoints_skip_the_search_gate(self, monkeypatch, call):
        stub_json_responses(monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex)
        stub_async_fail(
            monkeypatch, openalex, "_throttled_search_get", "endpoint took the search gate"
        )

        await call()


class TestCreditGateByCallClass:
    """A spent credit budget stops the calls that cost credits, and only those."""

    @staticmethod
    def _spend_the_budget():
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=25000.0, refused=True)

    @pytest.mark.parametrize(
        ("call", "payload"),
        [
            (lambda: openalex.get_work("10.1234/x"), _work("10.1234/x")),
            (
                lambda: openalex.autocomplete("attention"),
                {"meta": {"count": 1}, "results": [{"id": "W1"}]},
            ),
        ],
        ids=["singleton", "autocomplete"],
    )
    @pytest.mark.asyncio
    async def test_free_call_classes_resolve_on_a_spent_budget(self, monkeypatch, call, payload):
        requests = stub_json_responses(monkeypatch, payload, provider=openalex)
        self._spend_the_budget()

        result = await call()

        assert "error" not in result
        assert len(requests) == 1

    @pytest.mark.parametrize(
        ("call", "is_batch"),
        [
            (lambda: openalex.search_works("attention"), False),
            (lambda: openalex.get_works_batch(["10.1234/a", "10.1234/b"]), True),
        ],
        ids=["search", "batch"],
    )
    @pytest.mark.asyncio
    async def test_paid_call_classes_are_refused_on_a_spent_budget(
        self, monkeypatch, call, is_batch
    ):
        stub_no_network(monkeypatch, provider=openalex)
        self._spend_the_budget()

        result = await call()

        if is_batch:
            assert all("error" in entry for entry in result.values())
        else:
            assert "error" in result


# ---------------------------------------------------------------------------
# Institutions & autocomplete
# ---------------------------------------------------------------------------


class TestGetInstitution:
    @pytest.mark.asyncio
    async def test_a_ror_resolves_through_the_prefixed_path(self, monkeypatch):
        payload = {"id": "https://openalex.org/I27837315", "ror": "https://ror.org/00jmfr291"}
        requests = stub_json_responses(monkeypatch, payload, provider=openalex)

        await openalex.get_institution("https://ror.org/00jmfr291")

        assert requests[0].url.path == "/institutions/ror:00jmfr291"

    @pytest.mark.asyncio
    async def test_an_institution_and_an_author_do_not_share_a_single_flight_slot(
        self, monkeypatch
    ):
        payloads = [
            {"id": "https://openalex.org/A1", "display_name": "author"},
            {"id": "https://openalex.org/I1", "display_name": "institution"},
        ]
        stub_json_responses(monkeypatch, *payloads, slow=True, provider=openalex)

        author, institution = await asyncio.gather(
            openalex.get_author("A1"), openalex.get_institution("I1")
        )

        assert author["display_name"] == "author"
        assert institution["display_name"] == "institution"


class TestAutocomplete:
    @pytest.mark.asyncio
    async def test_sends_query_on_entity_path_without_per_page(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch,
            {"meta": {"count": 16534}, "results": [{"id": "https://openalex.org/I1"}]},
            provider=openalex,
        )

        result = await openalex.autocomplete("univ of mich", entity_type="institutions")

        assert requests[0].url.path == "/autocomplete/institutions"
        params = parse_qs(requests[0].url.query.decode())
        assert params["q"] == ["univ of mich"]
        assert "per-page" not in params
        assert result["total_results"] == 16534
        assert [i["id"] for i in result["items"]] == ["https://openalex.org/I1"]

    @pytest.mark.asyncio
    async def test_never_warms_the_cache(self, monkeypatch):
        warmed: list[tuple] = []
        monkeypatch.setattr(openalex.cache, "warm", lambda *a, **kw: warmed.append(a) or None)
        stub_json_responses(
            monkeypatch,
            {
                "meta": {"count": 1},
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "external_id": "https://doi.org/10.1234/a",
                        "display_name": "A paper",
                    }
                ],
            },
            provider=openalex,
        )

        await openalex.autocomplete("a paper")

        assert warmed == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload", [[], {"results": "nope"}, _BAD_JSON, {"meta": {"count": 1}}]
    )
    async def test_a_wrong_shape_is_an_error_not_an_empty_result(self, monkeypatch, payload):
        stub_json_responses(monkeypatch, payload, provider=openalex)

        result = await openalex.autocomplete("univ")

        assert result["retryable"] is True


# ---------------------------------------------------------------------------
# Cross-warming, batch ID resolution, citing works, filters
# ---------------------------------------------------------------------------


class TestWorkMappingCrossWarming:
    """Every full work fetch warms ``work_ids`` and ``pmids`` mappings so follow-up
    resolutions by OpenAlex work ID or PMID make zero additional HTTP requests."""

    WORK: ClassVar[dict[str, Any]] = {
        "id": "https://openalex.org/W4312223440",
        "doi": "https://doi.org/10.1234/x",
        "title": "A Great Work",
        "ids": {
            "openalex": "https://openalex.org/W4312223440",
            "doi": "https://doi.org/10.1234/x",
            "pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334",
        },
    }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("trigger", "is_list"),
        [
            (lambda: openalex.search_works("attention"), True),
            (lambda: openalex.get_work("10.1234/x"), False),
            (lambda: openalex.get_works_batch(["10.1234/x"]), True),
            (lambda: openalex.resolve_pmid("20079334"), False),
            (lambda: openalex.resolve_work_id("W4312223440"), False),
        ],
    )
    async def test_every_full_work_fetch_warms_id_mappings(self, monkeypatch, trigger, is_list):
        payload = {"meta": {"count": 1}, "results": [self.WORK]} if is_list else self.WORK
        requests = stub_json_responses(monkeypatch, payload, provider=openalex)

        await trigger()
        assert len(requests) == 1

        expected = {"doi": "10.1234/x", "openalex_id": "https://openalex.org/W4312223440"}
        assert await openalex.resolve_work_id("W4312223440") == expected
        assert await openalex.resolve_pmid("20079334") == expected
        assert (await openalex.get_work("10.1234/x"))["id"] == "https://openalex.org/W4312223440"
        assert len(requests) == 1


class TestResolveIdsBatch:
    """Batch resolution for PMIDs and OpenAlex work IDs (`resolve_pmids_batch`
    and `resolve_work_ids_batch`)."""

    @pytest.mark.asyncio
    async def test_empty_input_makes_no_requests(self, monkeypatch):
        stub_no_network(monkeypatch, provider=openalex)
        assert await openalex.resolve_pmids_batch([]) == {}
        assert await openalex.resolve_work_ids_batch([]) == {}

    @pytest.mark.asyncio
    async def test_rejects_invalid_shapes_locally_without_http(self, monkeypatch):
        stub_no_network(monkeypatch, provider=openalex)

        pmid_out = await openalex.resolve_pmids_batch(["not-a-pmid", "123456789"])
        assert pmid_out["not-a-pmid"]["not_found"] is True
        assert pmid_out["123456789"]["not_found"] is True
        assert cache.get_negative("openalex", "pmids", "not-a-pmid") is None

        wid_out = await openalex.resolve_work_ids_batch(["A12345678", "Wabc"])
        assert wid_out["a12345678"]["not_found"] is True
        assert wid_out["wabc"]["not_found"] is True
        assert cache.get_negative("openalex", "work_ids", "a12345678") is None

    @pytest.mark.asyncio
    async def test_serves_cached_positive_and_negative_hits_without_http(self, monkeypatch):
        stats.reset()
        cache.put(
            "openalex",
            "pmids",
            "20079334",
            {"doi": "10.1234/a", "openalex_id": "https://openalex.org/W1"},
        )
        cache.put_negative(
            "openalex",
            "pmids",
            "99999999",
            {"error": "No work found for PMID: 99999999", "not_found": True},
        )
        cache.put(
            "openalex",
            "work_ids",
            "w4312223440",
            {"doi": "10.1234/b", "openalex_id": "https://openalex.org/W4312223440"},
        )
        stub_no_network(monkeypatch, provider=openalex)

        pmid_out = await openalex.resolve_pmids_batch(["pmid:20079334", "99999999"])
        wid_out = await openalex.resolve_work_ids_batch(["W4312223440"])

        assert pmid_out["20079334"]["doi"] == "10.1234/a"
        assert pmid_out["99999999"]["not_found"] is True
        assert wid_out["w4312223440"]["doi"] == "10.1234/b"
        row = stats.snapshot()["providers"]["openalex"]
        assert row["cache_hits"] == 2
        assert row["negative_hits"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("batch_fn", "inputs", "expected_filter", "expected_keys", "cross_fn", "cross_id"),
        [
            (
                openalex.resolve_pmids_batch,
                ["pmid:20079334", "https://pubmed.ncbi.nlm.nih.gov/12345678", "20079334"],
                "pmid:20079334|12345678",
                ["20079334", "12345678"],
                openalex.resolve_work_id,
                "W4312223440",
            ),
            (
                openalex.resolve_work_ids_batch,
                ["W4312223440", "openalex:w4312223441", "https://openalex.org/W4312223440"],
                "openalex:w4312223440|w4312223441",
                ["w4312223440", "w4312223441"],
                openalex.resolve_pmid,
                "20079334",
            ),
        ],
    )
    async def test_resolve_ids_batch_fetches_and_cross_warms(
        self, monkeypatch, batch_fn, inputs, expected_filter, expected_keys, cross_fn, cross_id
    ):
        requests = stub_json_responses(
            monkeypatch,
            {
                "meta": {"count": 2},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": "https://doi.org/10.1234/a",
                        "title": "Work A",
                        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"},
                    },
                    {
                        "id": "https://openalex.org/W4312223441",
                        "doi": None,
                        "title": "DOI-less Work B",
                        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/12345678"},
                    },
                ],
            },
            provider=openalex,
        )

        out = await batch_fn(inputs)

        assert len(requests) == 1
        params = parse_qs(requests[0].url.query.decode())
        assert params["filter"] == [expected_filter]
        assert params["per-page"] == ["2"]
        assert list(out) == expected_keys
        assert out[expected_keys[0]] == {
            "doi": "10.1234/a",
            "openalex_id": "https://openalex.org/W4312223440",
        }
        assert out[expected_keys[1]] == {
            "doi": None,
            "openalex_id": "https://openalex.org/W4312223441",
        }
        assert (await openalex.get_work("10.1234/a"))["title"] == "Work A"
        assert (await openalex.get_work("W4312223441"))["title"] == "DOI-less Work B"
        assert (await cross_fn(cross_id))["doi"] == "10.1234/a"
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_chunks_past_batch_chunk_size_and_respects_force_refresh(self, monkeypatch):
        cache.put(
            "openalex",
            "work_ids",
            "w4300000000",
            {"doi": "10.1234/stale", "openalex_id": "https://openalex.org/W4300000000"},
        )

        def handler(request: httpx.Request) -> httpx.Response:
            raw = parse_qs(request.url.query.decode())["filter"][0]
            asked = raw.removeprefix("openalex:").split("|")
            return httpx.Response(
                200,
                json={
                    "meta": {"count": len(asked)},
                    "results": [
                        {
                            "id": f"https://openalex.org/{w.upper()}",
                            "doi": f"https://doi.org/10.1234/{w}",
                        }
                        for w in asked
                    ],
                },
            )

        requests = stub_transport(monkeypatch, handler, provider=openalex)

        wids = [f"W{4300000000 + i}" for i in range(openalex._BATCH_CHUNK_SIZE + 1)]
        out = await openalex.resolve_work_ids_batch(wids, force_refresh=True)

        assert len(requests) == 2
        assert len(out) == openalex._BATCH_CHUNK_SIZE + 1
        assert out["w4300000000"]["doi"] == "10.1234/w4300000000"

    @pytest.mark.asyncio
    async def test_trustworthy_miss_is_negative_cached_while_unattributed_or_truncated_is_retryable(
        self, monkeypatch
    ):
        stub_json_responses(
            monkeypatch,
            {
                "meta": {"count": 1},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": "https://doi.org/10.1234/a",
                        "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"},
                    }
                ],
            },
            {
                "meta": {"count": 5},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": "https://doi.org/10.1234/a",
                    }
                ],
            },
            {
                "meta": {"count": 2},
                "results": [
                    {
                        "id": "https://openalex.org/W4312223440",
                        "doi": "https://doi.org/10.1234/a",
                    },
                    "not-a-dict",
                ],
            },
            provider=openalex,
        )

        out1 = await openalex.resolve_pmids_batch(["20079334", "99999999"])
        assert out1["99999999"]["not_found"] is True
        assert cache.get_negative("openalex", "pmids", "99999999") is not None

        out2 = await openalex.resolve_work_ids_batch(
            ["W4312223440", "W9999999991"], force_refresh=True
        )
        assert out2["w9999999991"]["retryable"] is True
        assert "not_found" not in out2["w9999999991"]
        assert cache.get_negative("openalex", "work_ids", "w9999999991") is None

        out3 = await openalex.resolve_work_ids_batch(
            ["W4312223440", "W9999999992"], force_refresh=True
        )
        assert out3["w9999999992"]["retryable"] is True
        assert "not_found" not in out3["w9999999992"]
        assert cache.get_negative("openalex", "work_ids", "w9999999992") is None


class TestGetCitingWorks:
    @pytest.mark.asyncio
    async def test_pages_sorts_and_warms_works_cache(self, monkeypatch):
        citing = {
            "id": "https://openalex.org/W9999999999",
            "doi": "https://doi.org/10.1234/citing",
            "title": "Follow-up Study",
            "publication_year": 2025,
            "cited_by_count": 42,
        }
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 120}, "results": [citing]}, provider=openalex
        )

        result = await openalex.get_citing_works(
            "https://openalex.org/W4312223440", page=2, per_page=25, sort="publication_date"
        )

        assert result["total_results"] == 120
        assert len(result["items"]) == 1
        params = parse_qs(requests[0].url.query.decode())
        assert params["filter"] == ["cites:W4312223440"]
        assert params["sort"] == ["publication_date:desc"]
        assert params["page"] == ["2"]
        assert params["per-page"] == ["25"]
        assert cache.get(openalex.NAMESPACE, "works", "10.1234/citing", max_age_seconds=3600)

    @pytest.mark.asyncio
    async def test_invalid_work_id_rejected_locally(self, monkeypatch):
        stub_no_network(monkeypatch, provider=openalex)

        result = await openalex.get_citing_works("not-a-work-id")

        assert result["not_found"] is True


class TestSearchWorksFilters:
    @pytest.mark.asyncio
    async def test_year_range_author_id_oa_sort_and_page(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex
        )

        await openalex.search_works(
            "diffusion",
            from_year=2022,
            to_year=2025,
            author_id="https://openalex.org/A5023888391",
            is_oa=True,
            sort="cited_by_count",
            page=3,
            rows=15,
        )

        params = parse_qs(requests[0].url.query.decode())
        assert params["search"] == ["diffusion"]
        assert params["filter"] == [
            "publication_year:2022-2025,authorships.author.id:A5023888391,open_access.is_oa:true"
        ]
        assert params["sort"] == ["cited_by_count:desc"]
        assert params["page"] == ["3"]
        assert params["per-page"] == ["15"]

    @pytest.mark.asyncio
    async def test_author_works_with_orcid_and_blank_query_skips_search_gap(self, monkeypatch):
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 0}, "results": []}, provider=openalex
        )
        stub_async_fail(
            monkeypatch,
            openalex,
            "_throttled_search_get",
            "blank query should use the 1-credit filter path",
        )

        await openalex.search_works(
            "",
            author_id="orcid:0000-0002-1825-0097",
            from_year=2023,
            sort="publication_date",
        )

        params = parse_qs(requests[0].url.query.decode())
        assert "search" not in params
        assert params["filter"] == [
            "publication_year:>=2023,authorships.author.orcid:0000-0002-1825-0097"
        ]
        assert params["sort"] == ["publication_date:desc"]

    @pytest.mark.asyncio
    async def test_invalid_author_id_rejected_locally(self, monkeypatch):
        stub_no_network(monkeypatch, provider=openalex)

        result = await openalex.search_works("ml", author_id="not-an-id")

        assert result["not_found"] is True


class TestPmcidBatchResolution:
    @pytest.mark.asyncio
    async def test_resolve_pmcids_batch_chunks_and_warms(self, monkeypatch):
        work = {
            "id": "https://openalex.org/W100",
            "doi": "https://doi.org/10.1234/pmc-a",
            "ids": {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC100"},
        }
        requests = stub_json_responses(
            monkeypatch, {"meta": {"count": 1}, "results": [work]}, provider=openalex
        )

        out = await openalex.resolve_pmcids_batch(["PMC100", "PMC999"])

        assert out["pmc100"] == {
            "doi": "10.1234/pmc-a",
            "openalex_id": "https://openalex.org/W100",
        }
        assert out["pmc999"]["not_found"] is True
        params = parse_qs(requests[0].url.query.decode())
        assert params["filter"] == ["pmcid:pmc100|pmc999"]


class TestChemrxivDoiToggle:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("input_doi", "expected_alt"),
        [
            ("10.26434/chemrxiv.15000288", "10.26434/chemrxiv.15000288/v1"),
            ("10.26434/chemrxiv.11439984/v1", "10.26434/chemrxiv.11439984"),
        ],
    )
    async def test_toggles_v1_suffix_on_definitive_404(self, monkeypatch, input_doi, expected_alt):
        seen = stub_json_responses(
            monkeypatch,
            _Resp(404, {"error": "not found"}),
            _Resp(200, {"id": "https://openalex.org/W99", "title": "ChemRxiv Paper"}),
            provider=openalex,
        )

        result = await openalex.get_work(input_doi)
        assert result["id"] == "https://openalex.org/W99"
        assert len(seen) == 2
        assert expected_alt in str(seen[1].url)
