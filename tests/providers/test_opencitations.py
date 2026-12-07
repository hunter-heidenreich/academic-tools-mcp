"""Unit tests for ``providers/opencitations.py``."""

import asyncio
from urllib.parse import unquote, urlsplit

import pytest

from academic_tools_mcp.providers import opencitations
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON as _BAD_JSON,
    Resp as _Resp,
    stub_json_responses,
    stub_no_network,
)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

# The two directions, and the record field naming the other end of each link.
_DIRECTIONS = [
    (opencitations.get_references, "references", "cited"),
    (opencitations.get_citations, "citations", "citing"),
]


def _record(id_field, other_doi, **overrides):
    """One OpenCitations link record, in the shape the live API returns."""
    return {
        "oci": "06120344846-06802139111",
        id_field: f"omid:br/01 doi:{other_doi} openalex:W1 pmid:1",
        "creation": "2020-01-01",
        "journal_sc": "no",
        "author_sc": "no",
        **overrides,
    }


def _citations_response(citing_doi="10.5555/citing"):
    """A minimal valid OpenCitations /citations response (a list of records)."""
    return [_record("citing", citing_doi)]


# ---------------------------------------------------------------------------
# ID parsing
# ---------------------------------------------------------------------------


class TestParseIdsNonString:
    """The field comes from untyped JSON; a non-string reaches ``.split()``."""

    @pytest.mark.parametrize("raw", [True, 5, ["doi:10.1/a"], {"doi": "10.1/a"}, 1.5, None])
    def test_a_non_string_id_field_yields_no_ids(self, raw):
        assert opencitations._parse_ids(raw) == {}

    @pytest.mark.asyncio
    async def test_a_record_with_a_non_string_id_field_is_not_fatal(self, monkeypatch):
        stub_json_responses(monkeypatch, [{"cited": 7, "creation": "2020"}], provider=opencitations)

        result = await opencitations.get_references("10.1234/x")

        assert result["count"] == 1
        assert result["references"][0]["creation"] == "2020"


class TestParseIds:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (
                "omid:br/062102024238 doi:10.1103/physrevx.2.031001"
                " openalex:W3101024234 pmid:20079334",
                {
                    "omid": "br/062102024238",
                    "doi": "10.1103/physrevx.2.031001",
                    "openalex": "W3101024234",
                    "pmid": "20079334",
                },
            ),
            ("doi:10.1038/nature12373", {"doi": "10.1038/nature12373"}),
            ("", {}),
            ("   \n ", {}),
            ("omid br/01 doi:10.1/a", {"doi": "10.1/a"}),
            ("doi:10.1/a doi:10.1/b", {"doi": "10.1/b"}),
            ("omid:br/06:1", {"omid": "br/06:1"}),
            ("doi: omid:br/01", {"omid": "br/01"}),
        ],
        ids=[
            "full_string",
            "doi_only",
            "empty_string",
            "whitespace_only",
            "token_without_colon_dropped",
            "repeated_prefix_takes_last",
            "value_keeps_after_first_colon",
            "empty_value_dropped",
        ],
    )
    def test_parse_ids(self, raw, expected):
        assert opencitations._parse_ids(raw) == expected


# ---------------------------------------------------------------------------
# Record formatting
# ---------------------------------------------------------------------------


class TestFormatRecord:
    """The per-entry shape ``get_paper_references`` / ``get_paper_citations``
    promise the agent: flattened IDs, creation date, two self-citation flags."""

    def test_the_documented_keys_are_all_present(self):
        record = opencitations._format_record(_record("cited", "10.5555/c"), "cited")

        assert record == {
            "omid": "br/01",
            "doi": "10.5555/c",
            "openalex": "W1",
            "pmid": "1",
            "creation": "2020-01-01",
            "journal_self_citation": False,
            "author_self_citation": False,
        }

    @pytest.mark.parametrize(
        ("journal_sc", "author_sc", "journal_flag", "author_flag"),
        [
            ("yes", "no", True, False),
            ("no", "yes", False, True),
            ("yes", "yes", True, True),
        ],
    )
    def test_yes_is_the_only_true(self, journal_sc, author_sc, journal_flag, author_flag):
        raw = _record("cited", "10.5555/c", journal_sc=journal_sc, author_sc=author_sc)
        record = opencitations._format_record(raw, "cited")

        assert record["journal_self_citation"] is journal_flag
        assert record["author_self_citation"] is author_flag

    @pytest.mark.parametrize("value", ["YES", "Yes", "", None, True, 1])
    def test_anything_but_the_literal_yes_is_false(self, value):
        # Upstream emits exactly "yes"/"no"; a bool must come out of this, so
        # every other spelling degrades to False rather than leaking through.
        raw = _record("cited", "10.5555/c", journal_sc=value, author_sc=value)
        record = opencitations._format_record(raw, "cited")

        assert record["journal_self_citation"] is False
        assert record["author_self_citation"] is False

    def test_a_missing_creation_date_is_none_not_absent(self):
        raw = {"cited": "doi:10.5555/c"}
        assert opencitations._format_record(raw, "cited")["creation"] is None


# ---------------------------------------------------------------------------
# Malformed and anomalous bodies
# ---------------------------------------------------------------------------


class TestParseErrors:
    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_malformed_json_returns_retryable_error_and_is_not_cached(
        self, monkeypatch, fetch, kind, field
    ):
        good = [_record(field, "10.5555/other")]
        requests = stub_json_responses(monkeypatch, _BAD_JSON, good, provider=opencitations)

        first = await fetch("10.1234/x")
        assert first["retryable"] is True
        assert "not_found" not in first
        assert (await fetch("10.1234/x"))["count"] == 1
        assert len(requests) == 2


class TestMalformedPayloadShape:
    """A 200 that isn't the expected list of records is a parse failure, not an
    empty result: reported as "no references" it ends the agent's search."""

    @pytest.mark.parametrize("payload", [None, 5, "a string", True, {"status": "ok"}])
    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_a_non_list_body_errors_and_is_not_cached(
        self, monkeypatch, fetch, kind, field, payload
    ):
        good = [_record(field, "10.5555/other")]
        requests = stub_json_responses(monkeypatch, payload, good, provider=opencitations)

        first = await fetch("10.1234/x")
        assert first["retryable"] is True
        assert kind not in first

        assert (await fetch("10.1234/x"))["count"] == 1
        assert len(requests) == 2

    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_non_dict_entries_are_skipped_and_not_counted(
        self, monkeypatch, fetch, kind, field
    ):
        # `_format_record` calls `.get` on each entry: an AttributeError here
        # is in neither _PARSE_ERRORS nor HTTPX_ERRORS, so it would escape the
        # provider as a traceback. `count` must follow the kept records, not
        # the raw list.
        body = [_record(field, "10.5555/a"), "junk", None, 5, [], _record(field, "10.5555/b")]
        stub_json_responses(monkeypatch, body, provider=opencitations)

        result = await fetch("10.1234/x")

        assert result["count"] == 2
        assert [entry["doi"] for entry in result[kind]] == ["10.5555/a", "10.5555/b"]
        assert all(isinstance(entry, dict) for entry in result[kind])


class TestEmptyResult:
    """An unknown-but-well-formed DOI answers 200 with an empty list, not 404 —
    OpenCitations cannot tell "never indexed" from "indexed with zero edges",
    so an empty list is a real answer and is cached like any other."""

    @pytest.mark.parametrize(("fetch", "kind", "_field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_an_empty_list_is_a_zero_count_success_and_positive_cached(
        self, monkeypatch, fetch, kind, _field
    ):
        requests = stub_json_responses(monkeypatch, [], provider=opencitations)

        result = await fetch("10.1234/x")

        assert result == {kind: [], "count": 0}
        assert "error" not in result
        assert "not_found" not in result
        assert (await fetch("10.1234/x"))["count"] == 0
        assert len(requests) == 1
        assert cache.get(opencitations.NAMESPACE, kind, "10.1234/x") == {kind: [], "count": 0}
        assert cache.get_negative(opencitations.NAMESPACE, kind, "10.1234/x") is None


# ---------------------------------------------------------------------------
# The request path
# ---------------------------------------------------------------------------


class TestRequestPath:
    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_reserved_characters_are_percent_encoded(self, monkeypatch, fetch, kind, field):
        # A DOI containing '#' must be percent-encoded in the path; otherwise
        # httpx treats '#bar' as a fragment and requests the edges of the
        # wrong record (which then gets positive-cached).
        requests = stub_json_responses(
            monkeypatch, [_record(field, "10.5555/other")], provider=opencitations
        )

        await fetch("10.1234/foo#bar")

        url = str(requests[0].url)
        assert "%23" in url
        assert "#" not in url

    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_the_doi_prefix_and_the_dois_own_slash_stay_literal(
        self, monkeypatch, fetch, kind, field
    ):
        requests = stub_json_responses(
            monkeypatch, [_record(field, "10.5555/other")], provider=opencitations
        )

        await fetch("10.1038/nature12373")

        assert str(requests[0].url).endswith(f"/{kind}/doi:10.1038/nature12373")


class TestPathShorteningIsRefused:
    """A `.`/`..` segment is *removed* by RFC 3986 resolution after encoding —
    both characters are unreserved, so no `quote` escapes them. The shortened
    path answers 200 with a valid empty list, which would then cache as this
    DOI's edges for the full positive TTL."""

    @pytest.mark.parametrize("doi", ["10.1234/..", "10.1038/a/..", "10.1234/.", "10.1234/a/../b"])
    @pytest.mark.parametrize(("fetch", "kind", "_field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_it_is_a_definitive_miss_costing_no_request(
        self, monkeypatch, fetch, kind, _field, doi
    ):
        stub_no_network(monkeypatch, provider=opencitations)

        result = await fetch(doi)

        assert result["not_found"] is True
        assert doi in result["error"]
        assert "retryable" not in result

    @pytest.mark.parametrize(("fetch", "kind", "_field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_nothing_is_cached_for_it(self, monkeypatch, fetch, kind, _field):
        # Uncached on purpose: no request was spent, so nothing was learned
        # about the identifier that is worth holding for the negative TTL.
        stub_no_network(monkeypatch, provider=opencitations)

        await fetch("10.1234/..")

        assert cache.get_negative(opencitations.NAMESPACE, kind, "10.1234/..") is None
        assert cache.get(opencitations.NAMESPACE, kind, "10.1234/..") is None

    @pytest.mark.asyncio
    async def test_an_escaped_dot_segment_is_a_normal_identifier(self, monkeypatch):
        # The guard reads the *encoded* path, so a DOI whose suffix is a
        # literal '%2E%2E' addresses a real record and must not be refused.
        requests = stub_json_responses(monkeypatch, [], provider=opencitations)

        result = await opencitations.get_references("10.1234/%2E%2E")

        assert "error" not in result
        assert len(requests) == 1


# ---------------------------------------------------------------------------
# Cache keying and slot isolation
# ---------------------------------------------------------------------------


class TestCacheKeying:
    @pytest.mark.parametrize(("fetch", "kind", "field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_every_doi_spelling_shares_one_entry(self, monkeypatch, fetch, kind, field):
        requests = stub_json_responses(
            monkeypatch, [_record(field, "10.5555/other")], provider=opencitations
        )

        await fetch("10.1038/Nature12373")
        for spelling in (
            "10.1038/nature12373",
            "doi:10.1038/NATURE12373",
            "  https://doi.org/10.1038/nature12373  ",
            "http://dx.doi.org/10.1038/Nature12373",
        ):
            assert (await fetch(spelling))["count"] == 1

        assert len(requests) == 1

    @pytest.mark.parametrize(("fetch", "kind", "_field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_the_negative_entry_is_keyed_canonically(self, monkeypatch, fetch, kind, _field):
        requests = stub_json_responses(monkeypatch, _Resp(404), provider=opencitations)

        assert (await fetch("10.1234/MISSING"))["not_found"] is True
        assert (await fetch("https://doi.org/10.1234/missing"))["not_found"] is True

        assert len(requests) == 1


class TestSingleFlightIsolation:
    @pytest.mark.asyncio
    async def test_the_two_directions_are_two_in_flight_slots(self, monkeypatch):
        # One SingleFlight instance serves both directions, so the key has to
        # carry the kind: keyed on the canonical DOI alone, a concurrent
        # references+citations fetch would collapse into one request and the
        # follower would be served the other direction's payload.
        requests = stub_json_responses(
            monkeypatch,
            [_record("cited", "10.5555/cited")],
            [_record("citing", "10.5555/citing")],
            slow=True,
            provider=opencitations,
        )

        refs, cites = await asyncio.gather(
            opencitations.get_references("10.1234/x"),
            opencitations.get_citations("10.1234/x"),
        )

        assert len(requests) == 2
        assert {urlsplit(str(r.url)).path.split("/")[3] for r in requests} == {
            "references",
            "citations",
        }
        assert refs["references"][0]["doi"] == "10.5555/cited"
        assert cites["citations"][0]["doi"] == "10.5555/citing"


# ---------------------------------------------------------------------------
# 404: the definitive miss and its negative-cache entry
# ---------------------------------------------------------------------------


class TestNotFound:
    """The one branch writing a durable negative entry, and the only one that
    can carry `not_found` — the flag tools/graph.py forwards so an agent can
    tell "no edges for this DOI" from "OpenCitations was briefly unreachable".
    Rare in practice: an unknown DOI answers 200 with an empty list, so this
    covers a malformed path or an upstream route change."""

    @pytest.mark.parametrize(("fetch", "kind", "_field"), _DIRECTIONS)
    @pytest.mark.asyncio
    async def test_404_is_a_definitive_not_found_and_negative_cached(
        self, monkeypatch, fetch, kind, _field
    ):
        requests = stub_json_responses(monkeypatch, _Resp(404), provider=opencitations)

        first = await fetch("10.1234/missing")
        second = await fetch("10.1234/missing")

        assert kind in first["error"]
        assert first["not_found"] is True
        assert "retryable" not in first  # definitive
        assert first == second
        assert len(requests) == 1
        assert cache.get_negative(opencitations.NAMESPACE, kind, "10.1234/missing") is not None

    @pytest.mark.asyncio
    async def test_the_two_directions_cache_separately(self, monkeypatch):
        """The negative entry is keyed by direction, not by DOI alone."""
        requests = stub_json_responses(monkeypatch, _Resp(404), provider=opencitations)

        await opencitations.get_references("10.1234/missing")
        await opencitations.get_citations("10.1234/missing")

        assert len(requests) == 2


# ---------------------------------------------------------------------------
# Identifier round-trip
# ---------------------------------------------------------------------------


class TestNormalizedIdentifierReachesThePath:
    @pytest.mark.parametrize(
        "spelling",
        [
            "10.1038/nature12373",
            "doi:10.1038/nature12373",
            "DOI: 10.1038/nature12373",
            "https://doi.org/10.1038/nature12373",
            "  10.1038/nature12373  ",
        ],
    )
    @pytest.mark.asyncio
    async def test_a_url_or_prefixed_spelling_is_bare_in_the_path(self, monkeypatch, spelling):
        # A spelling that reached the path unnormalized would build
        # `.../doi:https://doi.org/10.1038/...` and fetch nothing.
        requests = stub_json_responses(monkeypatch, [], provider=opencitations)

        await opencitations.get_references(spelling, force_refresh=True)

        path = unquote(urlsplit(str(requests[-1].url)).path)
        assert path.endswith("/references/doi:10.1038/nature12373")


# ---------------------------------------------------------------------------
# Access token
# ---------------------------------------------------------------------------


class TestBuildHeaders:
    """Free and statistics-only, but OpenCitations asks for it and this client was
    the one here sending its upstream nothing.
    """

    def test_the_token_is_sent_when_configured(self, monkeypatch):
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "tok-123")
        assert opencitations._build_headers()["authorization"] == "tok-123"

    def test_no_authorization_header_without_one(self, monkeypatch):
        monkeypatch.delenv("OPENCITATIONS_ACCESS_TOKEN", raising=False)
        assert "authorization" not in opencitations._build_headers()

    @pytest.mark.parametrize("blank", ["   ", "\t", "\n"])
    def test_a_blank_token_is_unset(self, monkeypatch, blank):
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", blank)
        assert "authorization" not in opencitations._build_headers()

    @pytest.mark.parametrize("token", [None, "tok-123"])
    def test_the_descriptive_user_agent_is_sent_either_way(self, monkeypatch, token):
        # Gating the whole header dict on the token would send `python-httpx/x.y`
        # in the default configuration.
        if token is None:
            monkeypatch.delenv("OPENCITATIONS_ACCESS_TOKEN", raising=False)
        else:
            monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", token)
        assert opencitations._build_headers()["User-Agent"].startswith("academic-tools-mcp/")

    def test_a_contact_reaches_the_user_agent(self, monkeypatch):
        monkeypatch.setenv("OPENCITATIONS_MAILTO", "ops@example.com")
        assert "mailto:ops@example.com" in opencitations._build_headers()["User-Agent"]

    def test_the_token_buys_no_rate_tier(self, monkeypatch):
        # OpenCitations issues the token for usage statistics and says it is not
        # compulsory, so there is no widened tier to take with one.
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "tok-123")
        assert opencitations._MIN_REQUEST_GAP >= 60.0 / 180.0
        assert opencitations._MAX_CONCURRENT == 2


# ---------------------------------------------------------------------------
# Count endpoints
# ---------------------------------------------------------------------------

# The API path every request shares, so a test can assert only the endpoint segment.
_PATH_PREFIX = urlsplit(opencitations.OPENCITATIONS_BASE_URL).path

# The two tallies, and the getter for each.
_COUNTS = [
    (opencitations.get_reference_count, "reference-count"),
    (opencitations.get_citation_count, "citation-count"),
]


class TestCountOf:
    """The tally arrives as a *string* in a single-element list, so coercing it is
    the guard's whole job.
    """

    @pytest.mark.parametrize(
        ("records", "expected"),
        [
            ([{"count": "217"}], {"count": 217}),
            ([{"count": 5}], {"count": 5}),
            ([{"count": "0"}], {"count": 0}),
        ],
        ids=["string_count", "int_count", "zero"],
    )
    def test_valid_counts(self, records, expected):
        assert opencitations._count_of(records) == expected

    @pytest.mark.parametrize(
        "records",
        [
            [],  # always carries a row; a missing tally must not read as 0
            {},
            None,
            5,
            "217",
            [None],
            [["count", "1"]],
            [{}],
            [{"count": None}],
            [{"count": "many"}],
            [{"count": []}],
        ],
    )
    def test_every_other_shape_is_a_wrong_shape(self, records):
        assert opencitations._count_of(records) is None


class TestCountFetch:
    @pytest.mark.parametrize(("fetch", "kind"), _COUNTS)
    @pytest.mark.asyncio
    async def test_the_tally_is_returned_and_positive_cached(self, monkeypatch, fetch, kind):
        requests = stub_json_responses(monkeypatch, [{"count": "217"}], provider=opencitations)

        assert await fetch("10.1234/x") == {"count": 217}
        assert await fetch("10.1234/x") == {"count": 217}

        assert len(requests) == 1
        assert cache.get(opencitations.NAMESPACE, kind, "10.1234/x") == {"count": 217}

    @pytest.mark.parametrize(("fetch", "kind"), _COUNTS)
    @pytest.mark.asyncio
    async def test_the_path_is_the_count_endpoint(self, monkeypatch, fetch, kind):
        requests = stub_json_responses(monkeypatch, [{"count": "0"}], provider=opencitations)

        await fetch("10.1038/nature12373")

        path = unquote(urlsplit(str(requests[-1].url)).path)
        assert path.endswith(f"/{kind}/doi:10.1038/nature12373")

    @pytest.mark.parametrize(("fetch", "kind"), _COUNTS)
    @pytest.mark.asyncio
    async def test_a_zero_is_not_negative_cached(self, monkeypatch, fetch, kind):
        stub_json_responses(monkeypatch, [{"count": "0"}], provider=opencitations)

        result = await fetch("10.1234/x")

        assert "not_found" not in result
        assert cache.get_negative(opencitations.NAMESPACE, kind, "10.1234/x") is None

    @pytest.mark.parametrize(("fetch", "kind"), _COUNTS)
    @pytest.mark.asyncio
    async def test_a_wrong_shape_is_retryable_and_uncached(self, monkeypatch, fetch, kind):
        requests = stub_json_responses(monkeypatch, [], [{"count": "7"}], provider=opencitations)

        first = await fetch("10.1234/x")

        assert first["retryable"] is True
        assert "not_found" not in first
        assert cache.get(opencitations.NAMESPACE, kind, "10.1234/x") is None
        # Uncached, so a retry re-fetches rather than serving the error.
        assert await fetch("10.1234/x") == {"count": 7}
        assert len(requests) == 2

    @pytest.mark.parametrize(("fetch", "kind"), _COUNTS)
    @pytest.mark.asyncio
    async def test_a_path_shortening_identifier_costs_no_request(self, monkeypatch, fetch, kind):
        stub_no_network(monkeypatch, provider=opencitations)

        result = await fetch("10.1234/..")

        assert result["not_found"] is True
        assert cache.get_negative(opencitations.NAMESPACE, kind, "10.1234/..") is None

    @pytest.mark.asyncio
    async def test_a_tally_and_its_list_are_two_in_flight_slots(self, monkeypatch):
        # One SingleFlight serves the module, so a shared key would hand a caller
        # the other endpoint's payload.
        requests = stub_json_responses(
            monkeypatch, _citations_response(), slow=True, provider=opencitations
        )

        edges, tally = await asyncio.gather(
            opencitations.get_citations("10.1234/x"),
            opencitations.get_citation_count("10.1234/x"),
        )

        assert {unquote(urlsplit(str(r.url)).path).split("/doi:")[0] for r in requests} == {
            f"{_PATH_PREFIX}/citations",
            f"{_PATH_PREFIX}/citation-count",
        }
        # Each caller got its own endpoint's answer, not the other's.
        assert "citations" in edges
        assert "citations" not in tally

    @pytest.mark.asyncio
    async def test_a_tally_and_its_list_cache_separately(self, monkeypatch):
        stub_json_responses(monkeypatch, [{"count": "99"}], provider=opencitations)

        await opencitations.get_citation_count("10.1234/x")

        assert cache.get(opencitations.NAMESPACE, "citation-count", "10.1234/x") is not None
        assert cache.get(opencitations.NAMESPACE, "citations", "10.1234/x") is None


class TestRejectedToken:
    """A token OpenCitations refuses 403s *every* call — measured — and a 403 is
    neither retryable nor a miss, so a typo takes the provider dark silently.
    """

    @pytest.mark.asyncio
    async def test_a_403_names_the_setting_holding_the_token(self, monkeypatch):
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "bad-token")
        stub_json_responses(
            monkeypatch, _Resp(403, {"detail": "Invalid token"}), provider=opencitations
        )

        result = await opencitations.get_citations("10.1234/x")

        assert "OPENCITATIONS_ACCESS_TOKEN" in result["suggestion"]
        # An unclassified 4xx: not transient, and not a claim the DOI is absent.
        assert "retryable" not in result
        assert "not_found" not in result

    @pytest.mark.asyncio
    async def test_the_tally_endpoint_carries_the_same_hint(self, monkeypatch):
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "bad-token")
        stub_json_responses(
            monkeypatch, _Resp(403, {"detail": "Invalid token"}), provider=opencitations
        )

        result = await opencitations.get_citation_count("10.1234/x")

        assert "OPENCITATIONS_ACCESS_TOKEN" in result["suggestion"]

    @pytest.mark.asyncio
    async def test_a_403_without_a_token_gets_no_token_hint(self, monkeypatch):
        """Some other refusal; blaming a setting that is unset would misdirect."""
        monkeypatch.delenv("OPENCITATIONS_ACCESS_TOKEN", raising=False)
        stub_json_responses(
            monkeypatch, _Resp(403, {"detail": "Forbidden"}), provider=opencitations
        )

        result = await opencitations.get_citations("10.1234/x")

        assert "suggestion" not in result

    @pytest.mark.asyncio
    async def test_a_rejected_token_is_not_cached_as_a_miss(self, monkeypatch):
        """The DOI is fine; the config is not. Negative-caching it would outlast the fix."""
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "bad-token")
        stub_json_responses(
            monkeypatch, _Resp(403, {"detail": "Invalid token"}), provider=opencitations
        )

        await opencitations.get_citations("10.1234/x")

        assert cache.get_negative(opencitations.NAMESPACE, "citations", "10.1234/x") is None

    @pytest.mark.asyncio
    async def test_another_4xx_keeps_its_own_suggestion(self, monkeypatch):
        monkeypatch.setenv("OPENCITATIONS_ACCESS_TOKEN", "bad-token")
        stub_json_responses(
            monkeypatch,
            _Resp(400, {"detail": "not valid for parameter 'id'"}),
            provider=opencitations,
        )

        result = await opencitations.get_citations("10.1234/x")

        assert "suggestion" not in result
