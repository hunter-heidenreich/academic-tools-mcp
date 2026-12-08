from typing import Any

import httpx
import pytest

from academic_tools_mcp.providers import wikipedia
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON as _BAD_JSON,
    stub_json_responses,
    stub_no_network,
)

_SUMMARY_PAYLOAD = {
    "type": "standard",
    "title": "Cytochrome P450",
    "titles": {"canonical": "Cytochrome_P450", "normalized": "Cytochrome P450"},
    "description": "Class of enzymes",
    "extract": "Cytochromes P450 are a superfamily of enzymes.",
    "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Cytochrome_P450"}},
    "pageid": 709137,
    # Upstream sends this as a string, beside an int `pageid`.
    "revision": "1373673012",
    "timestamp": "2026-09-14T07:11:03Z",
    "wikibase_item": "Q407693",
}


# ---------------------------------------------------------------------------
# canonical_title — the single home for a title's spellings
# ---------------------------------------------------------------------------


class TestCanonicalTitle:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("Cytochrome P450", "Cytochrome_P450"),
            ("Cytochrome_P450", "Cytochrome_P450"),
            ("  Cytochrome P450  ", "Cytochrome_P450"),
            ("Cytochrome  P450", "Cytochrome_P450"),  # a run of spaces is one underscore
            ("Cytochrome_ P450", "Cytochrome_P450"),  # ...mixed with underscores too
            ("Cytochrome\tP450", "Cytochrome_P450"),  # any whitespace, as MediaWiki does
            ("photosynthesis", "Photosynthesis"),  # only the leading letter is folded
            ("AC/DC", "AC/DC"),  # a slash is part of the title, untouched here
            ("ßeta", "ßeta"),  # "ß".upper() is "SS" — a two-character expansion
            ("", ""),
            ("   ", ""),
            ("___", ""),
        ],
    )
    def test_collapses_one_articles_spellings(self, title, expected):
        assert wikipedia.canonical_title(title) == expected

    def test_case_distinct_titles_stay_distinct(self):
        """'PET' (the scan) and 'Pet' (the animal) are different articles.

        Folding the whole title maps both to one key and serves one summary
        for the other; Wikipedia auto-capitalizes the leading letter only.
        """
        assert wikipedia.canonical_title("PET") != wikipedia.canonical_title("Pet")
        assert wikipedia.canonical_title("pet") == wikipedia.canonical_title("Pet")


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _search_body(*rows: Any, totalhits: int = 0, suggestion: str | None = None) -> dict[str, Any]:
    """A ``list=search`` body, the shape ``formatversion=2`` returns."""
    info: dict[str, Any] = {"totalhits": totalhits}
    if suggestion is not None:
        info["suggestion"] = suggestion
    return {"batchcomplete": True, "query": {"searchinfo": info, "search": list(rows)}}


class TestSearch:
    @pytest.mark.asyncio
    async def test_parses_a_search_page(self, monkeypatch):
        """Hits carry a built url and a plain-text snippet; the total comes from upstream."""
        stub_json_responses(
            monkeypatch,
            _search_body(
                {"ns": 0, "title": "Article One", "pageid": 1, "snippet": "first"},
                {"ns": 0, "title": "Article Two", "pageid": 2, "snippet": "second"},
                totalhits=1371,
            ),
            provider=wikipedia,
        )

        result = await wikipedia.search("test query", limit=5)

        assert result == {
            "results": [
                {
                    "title": "Article One",
                    "url": "https://en.wikipedia.org/wiki/Article_One",
                    "snippet": "first",
                },
                {
                    "title": "Article Two",
                    "url": "https://en.wikipedia.org/wiki/Article_Two",
                    "snippet": "second",
                },
            ],
            "total_results": 1371,
            "did_you_mean": None,
        }

    @pytest.mark.asyncio
    async def test_empty_results(self, monkeypatch):
        """A well-formed response with no hits is an empty list, not an error."""
        stub_json_responses(monkeypatch, _search_body(), provider=wikipedia)

        result = await wikipedia.search("xyzzy nonexistent")

        assert result == {"results": [], "total_results": 0, "did_you_mean": None}

    @pytest.mark.asyncio
    async def test_single_hit(self, monkeypatch):
        stub_json_responses(
            monkeypatch,
            _search_body({"title": "Only", "snippet": "x"}, totalhits=1),
            provider=wikipedia,
        )

        assert (await wikipedia.search("q"))["results"] == [
            {"title": "Only", "url": "https://en.wikipedia.org/wiki/Only", "snippet": "x"}
        ]

    @pytest.mark.asyncio
    async def test_a_spelling_suggestion_survives_zero_hits(self, monkeypatch):
        """A typo is zero hits *plus* a correction, and the correction is the recovery.

        Without it the agent reads an empty list as "Wikipedia doesn't cover this",
        which is the failure the full-text switch exists to end.
        """
        stub_json_responses(
            monkeypatch,
            _search_body(suggestion="transformer architecture"),
            provider=wikipedia,
        )

        result = await wikipedia.search("transfomer architecure")

        assert result["results"] == []
        assert result["did_you_mean"] == "transformer architecture"

    @pytest.mark.asyncio
    async def test_snippet_markup_is_stripped_to_prose(self, monkeypatch):
        """CirrusSearch marks matches up, and markup read as content is what gets quoted."""
        stub_json_responses(
            monkeypatch,
            _search_body(
                {
                    "title": "Deep learning",
                    "snippet": 'In <span class="searchmatch">deep</span>\nlearning, '
                    "R&amp;D uses &lt;tensors&gt;",
                }
            ),
            provider=wikipedia,
        )

        assert (await wikipedia.search("q"))["results"][0]["snippet"] == (
            "In deep learning, R&D uses <tensors>"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("limit", "sent"),
        [
            (0, "1"),  # below the floor
            (1, "1"),
            (5, "5"),
            (wikipedia.MAX_SEARCH_LIMIT, str(wikipedia.MAX_SEARCH_LIMIT)),  # at the cap
            (wikipedia.MAX_SEARCH_LIMIT + 1, str(wikipedia.MAX_SEARCH_LIMIT)),  # one past
            (10_000, str(wikipedia.MAX_SEARCH_LIMIT)),
        ],
    )
    async def test_limit_is_clamped_on_the_wire(self, monkeypatch, limit, sent):
        """The clamp must reach the outgoing request, not just a local variable."""
        requests = stub_json_responses(monkeypatch, _search_body(), provider=wikipedia)

        await wikipedia.search("q", limit=limit)

        assert requests[0].url.params["srlimit"] == sent

    @pytest.mark.asyncio
    async def test_the_request_asks_for_full_text_hits(self, monkeypatch):
        """`list=search` is the whole point: opensearch matched titles only."""
        requests = stub_json_responses(monkeypatch, _search_body(), provider=wikipedia)

        await wikipedia.search("the scientist who discovered CRISPR")

        params = requests[0].url.params
        assert params["action"] == "query"
        assert params["list"] == "search"
        assert params["srsearch"] == "the scientist who discovered CRISPR"
        # Without `suggestion`, a typo is indistinguishable from an absent topic.
        assert params["srinfo"] == "totalhits|suggestion"

    def test_the_tool_validates_against_the_same_bound(self):
        """The tool's Field bound and the provider's clamp are one constant."""
        from academic_tools_mcp.tools import wikipedia as wikipedia_tools

        field = wikipedia_tools.search_wikipedia.__annotations__["limit"].__metadata__[0]
        assert [m.le for m in field.metadata if hasattr(m, "le")] == [wikipedia.MAX_SEARCH_LIMIT]
        assert str(wikipedia.MAX_SEARCH_LIMIT) in field.description


class TestSearchHardening:
    @pytest.mark.asyncio
    async def test_garbled_body_returns_retryable_error(self, monkeypatch):
        """A 200 with an unparseable body must not crash search()."""
        stub_json_responses(monkeypatch, _BAD_JSON, provider=wikipedia)

        result = await wikipedia.search("anything")

        assert "error" in result
        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_transport_failure_returns_an_error(self, monkeypatch):
        stub_json_responses(monkeypatch, httpx.ConnectError("no route"), provider=wikipedia)

        result = await wikipedia.search("anything")

        assert "error" in result
        assert "results" not in result

    @pytest.mark.asyncio
    async def test_rate_limit_is_reported_as_retryable(self, monkeypatch):
        stub_json_responses(monkeypatch, (429, {"error": "slow down"}), provider=wikipedia)

        result = await wikipedia.search("anything")

        assert result["retryable"] is True
        assert "results" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "payload",
        [
            {"batchcomplete": True},  # no `query` at all
            None,
            "not an object",
            ["q", ["Only"]],  # the old OpenSearch array
            {"query": "not an object"},
            {"query": {"search": "not a list"}},
            {"query": {"searchinfo": {"totalhits": 1}}},  # no `search`
            {"query": {"search": [None, 42]}},  # rows, none of them usable
            {"query": {"search": [{"pageid": 7}]}},  # a row with no title
            {"query": {"search": [{"title": "  "}]}},  # a title that isn't one
        ],
    )
    async def test_wrong_shape_is_an_error_never_an_empty_result(self, monkeypatch, payload):
        """Wrong shape must read as "retry", not as "no such article".

        The last three are the sharp ones: rows arrived, so the body is not an
        empty result set — dropping them all and reporting `[]` would tell the
        agent Wikipedia has nothing, ending a search a retry would have served.
        """
        stub_json_responses(monkeypatch, payload, provider=wikipedia)

        result = await wikipedia.search("q")

        assert result["retryable"] is True
        assert "results" not in result

    @pytest.mark.asyncio
    async def test_a_refused_request_is_not_retryable(self, monkeypatch):
        """MediaWiki refuses under HTTP 200, so `raise_for_status` never sees it.

        Read as a wrong shape it becomes `retryable: True`, sending the agent back
        at a request that cannot succeed; read as a result set it becomes "no
        matches". It is neither.
        """
        stub_json_responses(
            monkeypatch,
            {
                "error": {"code": "missingparam", "info": 'The "srsearch" parameter must be set.'},
                "servedby": "mw-api-ext",
            },
            provider=wikipedia,
        )

        result = await wikipedia.search("q")

        assert result["retryable"] is False
        assert "results" not in result
        assert "srsearch" in result["error"]
        assert result.get("not_found") is not True

    @pytest.mark.asyncio
    async def test_a_junk_row_beside_a_usable_one_keeps_the_usable_one(self, monkeypatch):
        """Partial junk degrades; total junk is the wrong-shape case above."""
        stub_json_responses(
            monkeypatch,
            _search_body({"title": "Good", "snippet": "s"}, {"pageid": 9}, None, totalhits=2),
            provider=wikipedia,
        )

        assert (await wikipedia.search("q"))["results"] == [
            {"title": "Good", "url": "https://en.wikipedia.org/wiki/Good", "snippet": "s"}
        ]

    @pytest.mark.asyncio
    async def test_a_missing_total_is_unknown_not_zero(self, monkeypatch):
        """`searchinfo` is not guaranteed, and 0 would be a claim the body never made."""
        stub_json_responses(
            monkeypatch,
            {"query": {"search": [{"title": "Only"}]}},
            provider=wikipedia,
        )

        assert (await wikipedia.search("q"))["total_results"] is None

    @pytest.mark.asyncio
    async def test_a_boolean_total_is_rejected(self, monkeypatch):
        """``bool`` subclasses ``int``, so ``isinstance(True, int)`` would report 1 hit."""
        stub_json_responses(
            monkeypatch,
            {"query": {"searchinfo": {"totalhits": True}, "search": [{"title": "Only"}]}},
            provider=wikipedia,
        )

        assert (await wikipedia.search("q"))["total_results"] is None


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


class TestGetSummary:
    @pytest.mark.asyncio
    async def test_parses_standard_page(self, monkeypatch):
        stub_json_responses(monkeypatch, _SUMMARY_PAYLOAD, provider=wikipedia)

        result = await wikipedia.get_summary("Cytochrome P450")

        assert result["title"] == "Cytochrome P450"
        assert result["type"] == "standard"
        assert result["description"] == "Class of enzymes"
        assert "superfamily" in result["extract"]
        assert result["url"] == "https://en.wikipedia.org/wiki/Cytochrome_P450"
        assert result["pageid"] == 709137
        assert result["canonical_title"] == "Cytochrome_P450"
        # Coerced from upstream's string, so an agent can compare and sort it.
        assert result["revision"] == 1373673012
        assert result["timestamp"] == "2026-09-14T07:11:03Z"
        assert result["wikibase_item"] == "Q407693"
        assert cache.get(wikipedia.NAMESPACE, "summaries", "Cytochrome_P450") is not None

    @pytest.mark.asyncio
    async def test_the_permalink_names_the_revision_read(self, monkeypatch):
        """`url` is whatever the article later becomes; only this names what was read.

        A note citing the live URL cites a moving target — the point of carrying a
        revision at all.
        """
        stub_json_responses(monkeypatch, _SUMMARY_PAYLOAD, provider=wikipedia)

        result = await wikipedia.get_summary("Cytochrome P450")

        assert result["permalink"] == (
            "https://en.wikipedia.org/w/index.php?title=Cytochrome_P450&oldid=1373673012"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("revision", [None, "", "abc", "12.5", 1.5, {"id": 1}, True])
    async def test_a_permalink_is_omitted_rather_than_guessed(self, monkeypatch, revision):
        """Half a permalink resolves to the live page, which is the thing it exists
        to not be — so an unusable revision yields no link at all."""
        stub_json_responses(
            monkeypatch, {**_SUMMARY_PAYLOAD, "revision": revision}, provider=wikipedia
        )

        result = await wikipedia.get_summary("Cytochrome P450")

        assert result["permalink"] == ""
        assert result["revision"] is None

    @pytest.mark.asyncio
    async def test_a_disambiguation_page_carries_no_extract(self, monkeypatch):
        """Its extract describes one candidate meaning and reads exactly like a real
        summary, so an agent that doesn't branch on `type` cites it as the article's."""
        stub_json_responses(
            monkeypatch,
            {
                **_SUMMARY_PAYLOAD,
                "type": "disambiguation",
                "title": "Transformer",
                "titles": {"canonical": "Transformer_(disambiguation)"},
                "extract": "A transformer is a device that transfers electrical energy.",
            },
            provider=wikipedia,
        )

        result = await wikipedia.get_summary("Transformer (disambiguation)")

        assert result["type"] == "disambiguation"
        assert result["extract"] == ""
        # The rest of the record still answers "which page did I land on".
        assert result["url"] == "https://en.wikipedia.org/wiki/Cytochrome_P450"

    @pytest.mark.asyncio
    async def test_a_redirect_warms_the_target_key(self, monkeypatch):
        """A redirect answers under the target's title, so the record is the target's
        filed under an alias — warming the resolved key spares the next caller a
        request for a page already on disk."""
        requests = stub_json_responses(
            monkeypatch,
            {
                **_SUMMARY_PAYLOAD,
                "title": "Transformer (deep learning)",
                "titles": {"canonical": "Transformer_(deep_learning)"},
            },
            provider=wikipedia,
        )

        await wikipedia.get_summary("Transformer model")

        assert cache.get(wikipedia.NAMESPACE, "summaries", "Transformer_model") is not None
        assert (
            cache.get(wikipedia.NAMESPACE, "summaries", "Transformer_(deep_learning)") is not None
        )

        # The target now serves from cache: the redirect paid for both.
        await wikipedia.get_summary("Transformer (deep learning)")
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_404_is_a_definitive_miss_and_is_negative_cached(self, monkeypatch):
        """`not_found` is what tells "doesn't exist" from "couldn't check"."""
        requests = stub_json_responses(
            monkeypatch, (404, {"title": "Not found."}), provider=wikipedia
        )

        result = await wikipedia.get_summary("This_Does_Not_Exist_xyzzy123")

        assert result["not_found"] is True
        assert "error" in result
        assert (
            cache.get_negative(wikipedia.NAMESPACE, "summaries", "This_Does_Not_Exist_xyzzy123")
            is not None
        )

        # The negative entry serves the retry: no second request upstream.
        await wikipedia.get_summary("This_Does_Not_Exist_xyzzy123")
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_one_spelling_per_article_is_one_fetch(self, monkeypatch):
        """Every spacing of a title shares one cache key, hence one request."""
        requests = stub_json_responses(monkeypatch, _SUMMARY_PAYLOAD, provider=wikipedia)

        first = await wikipedia.get_summary("Cytochrome P450")
        second = await wikipedia.get_summary("Cytochrome_P450")
        third = await wikipedia.get_summary("  cytochrome  P450 ")

        assert len(requests) == 1
        assert first == second == third


class TestSummaryHardening:
    @pytest.mark.asyncio
    async def test_garbled_body_returns_retryable_error(self, monkeypatch):
        """A 200 with an unparseable body must not crash — nor cache."""
        stub_json_responses(monkeypatch, _BAD_JSON, provider=wikipedia)

        result = await wikipedia.get_summary("Some Title")

        assert result["retryable"] is True
        assert cache.get(wikipedia.NAMESPACE, "summaries", "Some_Title") is None

    @pytest.mark.asyncio
    async def test_non_dict_body_returns_error(self, monkeypatch):
        """A 200 whose JSON is a list (not a dict) must not raise AttributeError."""
        stub_json_responses(monkeypatch, ["unexpected", "shape"], provider=wikipedia)

        result = await wikipedia.get_summary("Some Title")

        assert result["retryable"] is True
        assert cache.get(wikipedia.NAMESPACE, "summaries", "Some_Title") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"status": "ok"},
            {"title": "X"},  # missing type
            {"type": "standard"},  # missing title
            {"title": "   ", "type": "standard"},
            {"title": "X", "type": "   "},
            {"title": None, "type": "standard"},
            {"title": "X", "type": 42},
        ],
    )
    async def test_a_missing_title_or_type_is_retryable_and_uncached(self, monkeypatch, body):
        """An empty or error-envelope 200 must not positive-cache a hollow summary
        for the 30-day TTL."""
        stub_json_responses(monkeypatch, body, provider=wikipedia)

        result = await wikipedia.get_summary("Some Title")

        assert result["retryable"] is True
        assert cache.get(wikipedia.NAMESPACE, "summaries", "Some_Title") is None

    @pytest.mark.asyncio
    async def test_null_or_wrong_typed_optional_fields_degrade_cleanly(self, monkeypatch):
        """Upstream ``null`` or non-scalar values on ``extract``, ``description`` and
        ``pageid`` degrade to their empty/None defaults rather than leaking wrong types."""
        stub_json_responses(
            monkeypatch,
            {
                **_SUMMARY_PAYLOAD,
                "extract": None,
                "description": ["not", "a", "string"],
                "pageid": True,
            },
            provider=wikipedia,
        )

        result = await wikipedia.get_summary("Cytochrome P450")

        assert result["extract"] == ""
        assert result["description"] is None
        assert result["pageid"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content_urls",
        [
            None,
            [],
            "https://en.wikipedia.org/wiki/X",
            {},
            {"desktop": None},
            {"desktop": "https://en.wikipedia.org/wiki/X"},
            {"desktop": {}},
            {"desktop": {"page": 42}},
        ],
    )
    async def test_wrong_shape_content_urls_degrades_to_an_empty_url(
        self, monkeypatch, content_urls
    ):
        """Every level here is untyped JSON, and the AttributeError a non-dict
        raises is caught by neither _PARSE_ERRORS nor HTTPX_ERRORS — it escapes
        get_summary as a traceback."""
        stub_json_responses(
            monkeypatch,
            {"type": "standard", "title": "X", "content_urls": content_urls},
            provider=wikipedia,
        )

        result = await wikipedia.get_summary("X")

        assert result["url"] == ""
        assert result["title"] == "X"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "titles", [None, "Cytochrome_P450", [], 42, {}, {"canonical": None}, {"canonical": 7}]
    )
    async def test_wrong_shape_titles_degrades_to_an_empty_canonical(self, monkeypatch, titles):
        """`titles` is the `content_urls` hazard again, and it feeds the permalink —
        a canonical of the wrong type would build a link to nothing."""
        stub_json_responses(monkeypatch, {**_SUMMARY_PAYLOAD, "titles": titles}, provider=wikipedia)

        result = await wikipedia.get_summary("X")

        assert result["canonical_title"] == ""
        assert result["permalink"] == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, 42, [], {"id": "Q1"}])
    async def test_a_wrong_typed_wikibase_item_degrades_to_none(self, monkeypatch, value):
        """A QID is chained on to Wikidata, so a non-string must not reach the agent
        looking like one."""
        stub_json_responses(
            monkeypatch, {**_SUMMARY_PAYLOAD, "wikibase_item": value}, provider=wikipedia
        )

        assert (await wikipedia.get_summary("X"))["wikibase_item"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", [None, 42, [], {"at": "now"}])
    async def test_a_wrong_typed_timestamp_degrades_to_none(self, monkeypatch, value):
        stub_json_responses(
            monkeypatch, {**_SUMMARY_PAYLOAD, "timestamp": value}, provider=wikipedia
        )

        assert (await wikipedia.get_summary("X"))["timestamp"] is None


class TestTitleAddressesARecord:
    @pytest.mark.asyncio
    async def test_slash_in_title_is_percent_encoded(self, monkeypatch):
        """A title like 'AC/DC' must encode the slash, not split the path."""
        requests = stub_json_responses(
            monkeypatch, {"type": "standard", "title": "AC/DC"}, provider=wikipedia
        )

        await wikipedia.get_summary("AC/DC")

        # raw_path, not path: httpx decodes the latter back to a slash.
        assert requests[0].url.raw_path == b"/api/rest_v1/page/summary/AC%2FDC"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("title", ["..", ".", " .. ", "", "   ", "___"])
    async def test_a_title_that_does_not_address_a_record_is_refused(self, monkeypatch, title):
        """A title that shortens the path is refused, unspent and uncached.

        `quote` can't escape a `.`/`..` segment, and /page answers 200 with a
        dict — which would cache as this title's summary for the full TTL.
        """
        stub_no_network(monkeypatch, provider=wikipedia)

        result = await wikipedia.get_summary(title)

        assert result["not_found"] is True
        canonical = wikipedia.canonical_title(title)
        assert cache.get(wikipedia.NAMESPACE, "summaries", canonical) is None
        assert cache.get_negative(wikipedia.NAMESPACE, "summaries", canonical) is None

    @pytest.mark.asyncio
    async def test_a_dot_inside_a_title_is_fine(self, monkeypatch):
        """Only a whole segment of `.`/`..` is removed — 'R.E.M.' is a record."""
        requests = stub_json_responses(
            monkeypatch, {"type": "standard", "title": "R.E.M."}, provider=wikipedia
        )

        result = await wikipedia.get_summary("R.E.M.")

        assert len(requests) == 1
        assert result["title"] == "R.E.M."
