import pytest

from academic_tools_mcp.net import http
from academic_tools_mcp.providers import biorxiv
from academic_tools_mcp.store import cache
from tests.helpers.json_transport import (
    BAD_JSON as _BAD_JSON,
    Resp as _Resp,
    stub_json_responses,
    stub_routes,
    stub_text_responses,
)

# ---------------------------------------------------------------------------
# DOI normalization
# ---------------------------------------------------------------------------


class TestNormalizeDoi:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("doi:10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("DOI:10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("https://doi.org/10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("http://doi.org/10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("https://dx.doi.org/10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            (
                "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1",
                "10.1101/2024.01.01.573838",
            ),
            (
                "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v2.full.pdf",
                "10.1101/2024.01.01.573838",
            ),
            (
                "https://www.medrxiv.org/content/10.1101/2020.09.09.20191205v1",
                "10.1101/2020.09.09.20191205",
            ),
            ("  10.1101/2024.01.01.573838  ", "10.1101/2024.01.01.573838"),
            (
                "https://biorxiv.org/content/10.1101/2024.01.01.573838v1",
                "10.1101/2024.01.01.573838",
            ),
            ("https://doi.org/10.1101/2024.01.01.573838?ref=foo", "10.1101/2024.01.01.573838"),
            ("https://doi.org/10.1101/2024.01.01.573838#abstract", "10.1101/2024.01.01.573838"),
            (
                "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1?download=1",
                "10.1101/2024.01.01.573838",
            ),
            (
                "https://www.medrxiv.org/content/10.1101/2020.09.09.20191205v2.full.pdf?x=1",
                "10.1101/2020.09.09.20191205",
            ),
        ],
    )
    def test_spellings(self, raw, expected):
        assert biorxiv._normalize_doi(raw) == expected


class TestVersionlessIdentity:
    """A bioRxiv DOI names the paper, not a version — the opposite of arXiv.

    bioRxiv mints one DOI for every version, the details API is only ever asked
    for the whole set (``/na/``) and ``_pick_latest_version`` takes the newest,
    so a version-suffixed key names no distinct record. Upstream rejects one
    outright ("DOI not recognizable"), which the details endpoint reports as a
    well-formed *empty* collection — i.e. it would be negative-cached as a
    definitive miss.
    """

    @pytest.mark.parametrize(
        "spelling",
        [
            "10.1101/2024.01.01.573838v1",
            "10.1101/2024.01.01.573838v12",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1/",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v2.full",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v2.full.pdf",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1.abstract",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1.full-text",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1.supplementary-material",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1.article-info",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838.full.pdf",
            "HTTPS://WWW.BIORXIV.ORG/content/10.1101/2024.01.01.573838v1",
            "https://www.BioRxiv.org/content/10.1101/2024.01.01.573838v1",
            "www.biorxiv.org/content/10.1101/2024.01.01.573838v1",
            "biorxiv.org/content/10.1101/2024.01.01.573838v1",
            "https://www.medrxiv.org/content/10.1101/2024.01.01.573838v3.full.pdf",
        ],
    )
    def test_every_rendering_collapses_to_the_bare_doi(self, spelling):
        assert biorxiv.canonical_key(spelling) == "10.1101/2024.01.01.573838"

    @pytest.mark.parametrize(
        "spelling",
        [
            "HTTPS://WWW.BIORXIV.ORG/content/10.1101/2024.01.01.573838v1",
            "www.biorxiv.org/content/10.1101/2024.01.01.573838v1",
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1/",
            "10.1101/2024.01.01.573838v1",
        ],
    )
    def test_a_spelling_the_shape_test_misses_is_routed_elsewhere(self, spelling):
        # A spelling `is_biorxiv_doi` rejects is not merely unfetchable: manual
        # files it under its own namespace with a key that is already
        # biorxiv's, so the same paper caches, downloads and converts twice.
        from academic_tools_mcp import manual

        assert biorxiv.is_biorxiv_doi(spelling) is True
        assert manual.resolve_target(spelling)["namespace"] == biorxiv.NAMESPACE
        assert manual.resolve_metadata_source(spelling) == "biorxiv"

    @pytest.mark.parametrize(
        "other",
        ["10.1038/nature12373", "10.18653/v1/P16-1160", "10.5555/x.full", "10.1234/abcv2"],
    )
    def test_a_foreign_doi_is_left_alone(self, other):
        # The version rule is gated on the 10.1101/ prefix: `_normalize_doi`
        # also sees every non-bioRxiv DOI, through `is_biorxiv_doi`.
        assert biorxiv._normalize_doi(other) == other
        assert biorxiv.is_biorxiv_doi(other) is False


class TestCanonicalKeyAndIsBiorxivDoi:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
            ("https://doi.org/10.1101/2024.01.01.573838", "10.1101/2024.01.01.573838"),
        ],
    )
    def test_canonical_key(self, raw, expected):
        assert biorxiv.canonical_key(raw) == expected

    @pytest.mark.parametrize(
        ("doi", "expected"),
        [
            ("10.1101/2024.01.01.573838", True),
            ("10.1038/s41586-024-00001-1", False),
            ("10.18653/v1/2023.acl-long.1", False),
        ],
    )
    def test_is_biorxiv_doi(self, doi, expected):
        assert biorxiv.is_biorxiv_doi(doi) is expected


# ---------------------------------------------------------------------------
# Author parsing
# ---------------------------------------------------------------------------


class TestParseAuthors:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Smith, J.; Doe, Jane A.", ["J. Smith", "Jane A. Doe"]),
            ("", []),
            ("Einstein, A.", ["A. Einstein"]),
            ("Smith, J.;", ["J. Smith"]),
            ("Consortium, T.", ["T. Consortium"]),
            # Corporate author has no "Last, First" to invert.
            ("The Tabula Muris Consortium", ["The Tabula Muris Consortium"]),
            ("Smith,", ["Smith"]),
            (", J.", ["J."]),
            # partition(",") splits once, so a suffix rides along with the given name.
            ("Smith, J., Jr.", ["J., Jr. Smith"]),
            ("   ", []),
            (";;;", []),
            ("Doe, A.; ; Roe, B.", ["A. Doe", "B. Roe"]),
            ("A, X.; B, Y.; C, Z.; D, W.", ["X. A", "Y. B", "Z. C", "W. D"]),
            # `authors` present as JSON null reaches here from _parse_paper.
            (None, []),
        ],
    )
    def test_parse_authors(self, raw, expected):
        assert biorxiv._parse_authors(raw) == [{"name": name} for name in expected]


# ---------------------------------------------------------------------------
# Version selection
# ---------------------------------------------------------------------------


class TestPickLatestVersion:
    def test_single_version(self):
        collection = [{"version": "1", "title": "Paper"}]
        assert biorxiv._pick_latest_version(collection)["version"] == "1"

    def test_multiple_versions(self):
        collection = [
            {"version": "1", "title": "Paper v1"},
            {"version": "3", "title": "Paper v3"},
            {"version": "2", "title": "Paper v2"},
        ]
        result = biorxiv._pick_latest_version(collection)
        assert result["version"] == "3"
        assert result["title"] == "Paper v3"


# ---------------------------------------------------------------------------
# Paper parsing
# ---------------------------------------------------------------------------


_SAMPLE_RAW = {
    "doi": "10.1101/2024.01.01.573838",
    "title": "A Great Discovery",
    "authors": "Fujii, S.; Wang, Y.",
    "author_corresponding": "Thaddeus S Stappenbeck",
    "author_corresponding_institution": "Cleveland Clinic",
    "date": "2024-01-02",
    "version": "2",
    "type": "new results",
    "license": "cc_by",
    "category": "cell biology",
    "abstract": "We discovered something great.",
    "server": "bioRxiv",
    "published": "10.1038/s41586-024-00001-1",
    "jatsxml": "https://www.biorxiv.org/content/early/2024/01/02/2024.01.01.573838.source.xml",
    "funder": "NA",
}

_MEDRXIV_RAW = {
    "doi": "10.1101/2020.09.09.20191205",
    "title": "A Medical Study",
    "authors": "Doe, J.",
    "author_corresponding": "J. Doe",
    "author_corresponding_institution": "Hospital",
    "date": "2020-09-10",
    "version": "1",
    "type": "PUBLISHAHEADOFPRINT",
    "license": "cc_no",
    "category": "infectious diseases",
    "abstract": "A medical abstract.",
    "server": "medRxiv",
    "published": "NA",
    "jatsxml": "https://www.medrxiv.org/content/early/2020/09/10/2020.09.09.20191205.source.xml",
    "funder": "NA",
}


class TestParsePaper:
    def test_parses_biorxiv_record(self):
        result = biorxiv._parse_paper(_SAMPLE_RAW)
        assert result["doi"] == "10.1101/2024.01.01.573838"
        assert result["title"] == "A Great Discovery"
        assert result["date"] == "2024-01-02"
        assert result["version"] == "2"
        assert result["category"] == "cell biology"
        assert result["server"] == "biorxiv"
        assert [a["name"] for a in result["authors"]] == ["S. Fujii", "Y. Wang"]
        assert result["author_corresponding"] == "Thaddeus S Stappenbeck"
        assert result["author_corresponding_institution"] == "Cleveland Clinic"
        assert result["published_doi"] == "10.1038/s41586-024-00001-1"
        assert result["abstract"] == "We discovered something great."
        assert (
            result["pdf_url"]
            == "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v2.full.pdf"
        )

    def test_parses_medrxiv_record(self):
        result = biorxiv._parse_paper(_MEDRXIV_RAW)
        assert result["server"] == "medrxiv"
        assert result["published_doi"] is None
        assert (
            result["pdf_url"]
            == "https://www.medrxiv.org/content/10.1101/2020.09.09.20191205v1.full.pdf"
        )

    @pytest.mark.parametrize(
        "raw",
        [
            _MEDRXIV_RAW,
            dict(_SAMPLE_RAW, published=""),
            {k: v for k, v in _SAMPLE_RAW.items() if k != "published"},
        ],
        ids=["NA", "empty", "missing"],
    )
    def test_absent_published_doi_becomes_none(self, raw):
        assert biorxiv._parse_paper(raw)["published_doi"] is None


# ---------------------------------------------------------------------------
# Malformed-body / parse-error handling and get_paper integration
# ---------------------------------------------------------------------------


class TestSafeVersion:
    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            ({"version": "3"}, 3),
            ({"version": "03"}, 3),
            ({"version": 3}, 3),
            ({}, 0),
            ({"version": None}, 0),
            ({"version": ""}, 0),
            ({"version": "latest"}, 0),
            ({"version": "2.5"}, 0),
            ({"version": ["1"]}, 0),
        ],
    )
    def test_junk_sorts_to_the_bottom(self, entry, expected):
        assert biorxiv._safe_version(entry) == expected


class TestCollectionOf:
    """The shape guard: ``None`` is 'wrong shape', a list is 'well-formed'.

    Only the second is evidence about whether the DOI exists, and only a
    well-formed *empty* one is negative-cached.
    """

    @pytest.mark.parametrize(
        "body",
        [None, 5, "a string", [1, 2, 3], True, {}, {"collection": None}, {"collection": {"a": 1}}],
    )
    def test_wrong_shape_is_none(self, body):
        assert biorxiv._collection_of(body) is None

    def test_all_non_dict_entries_is_malformed_not_empty(self):
        assert biorxiv._collection_of({"collection": [1, "two"]}) is None

    def test_a_mixed_list_salvages_the_usable_entries(self):
        assert biorxiv._collection_of({"collection": [1, {"a": 1}, "two"]}) == [{"a": 1}]

    def test_well_formed_empty_is_a_list(self):
        assert biorxiv._collection_of({"collection": []}) == []

    def test_the_real_not_found_body_is_well_formed_empty(self):
        # What api.biorxiv.org actually answers for an unknown DOI: a 200
        # carrying a status message *and* an empty collection.
        body = {"messages": [{"status": "no posts found"}], "collection": []}
        assert biorxiv._collection_of(body) == []


def _collection(**overrides):
    """A minimal valid bioRxiv details collection wrapping one entry."""
    entry = {
        "doi": "10.1101/2024.01.01.573838",
        "title": "A Great Discovery",
        "authors": "Fujii, S.",
        "version": "1",
        "server": "bioRxiv",
        "published": "NA",
    }
    entry.update(overrides)
    return {"collection": [entry]}


class TestGetPaperParseErrors:
    @pytest.mark.asyncio
    async def test_malformed_json_returns_retryable_error_and_is_not_negative_cached(
        self, monkeypatch
    ):
        calls = stub_json_responses(
            monkeypatch, _BAD_JSON, _BAD_JSON, _BAD_JSON, _BAD_JSON, provider=biorxiv
        )

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert result.get("retryable") is True
        canonical = biorxiv.canonical_key("10.1101/2024.01.01.573838")
        assert cache.get_negative(biorxiv.NAMESPACE, "papers", canonical) is None

        first = len(calls)
        await biorxiv.get_paper("10.1101/2024.01.01.573838")
        assert len(calls) > first, "transient parse failure must not be cached; retry re-fetches"

    @pytest.mark.asyncio
    async def test_bad_version_returns_no_crash(self, monkeypatch):
        # A non-numeric version in a multi-version collection must not raise
        # ValueError out of ``_pick_latest_version`` (the single-entry case
        # short-circuits before int(); only 2+ entries hit the int() sort key).
        bad = {
            "collection": [
                {
                    "doi": "10.1101/2024.01.01.573838",
                    "title": "v1",
                    "authors": "Fujii, S.",
                    "version": "1",
                    "server": "bioRxiv",
                    "published": "NA",
                },
                {
                    "doi": "10.1101/2024.01.01.573838",
                    "title": "vlatest",
                    "authors": "Fujii, S.",
                    "version": "latest",
                    "server": "bioRxiv",
                    "published": "NA",
                },
            ]
        }
        stub_json_responses(monkeypatch, bad, provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" not in result
        # The numeric version sorts above the unparseable one (treated as 0).
        assert result["title"] == "v1"


class TestGetPaperIntegration:
    @pytest.mark.asyncio
    async def test_success_parses_collection(self, monkeypatch):
        stub_json_responses(monkeypatch, _collection(), provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert result["title"] == "A Great Discovery"
        assert result["doi"] == "10.1101/2024.01.01.573838"
        assert result["server"] == "biorxiv"

    @pytest.mark.asyncio
    async def test_medrxiv_fallback(self, monkeypatch):
        # Empty bioRxiv response, then a populated medRxiv response.
        med = _collection(
            doi="10.1101/2020.09.09.20191205", title="A Medical Study", server="medRxiv"
        )
        calls = stub_json_responses(monkeypatch, {"collection": []}, med, provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2020.09.09.20191205")

        assert len(calls) == 2, "empty bioRxiv response should trigger medRxiv fallback"
        assert result["title"] == "A Medical Study"
        assert result["server"] == "medrxiv"

    @pytest.mark.asyncio
    async def test_not_found_negative_cached(self, monkeypatch):
        calls = stub_json_responses(
            monkeypatch, {"collection": []}, {"collection": []}, provider=biorxiv
        )

        result = await biorxiv.get_paper("10.1101/9999.99.99.999999")
        assert "error" in result

        canonical = biorxiv.canonical_key("10.1101/9999.99.99.999999")
        assert cache.get_negative(biorxiv.NAMESPACE, "papers", canonical) is not None

        before = len(calls)
        await biorxiv.get_paper("10.1101/9999.99.99.999999")
        assert len(calls) == before, "not-found is negative-cached; retry served from cache"


class TestMalformedPayloadShape:
    """A 200 whose body is valid JSON but the wrong shape must surface the
    uniform {error, retryable} contract, not raise.

    ``data.get("collection", [])`` raises AttributeError on a JSON ``null`` or
    scalar, and a collection of non-dicts raises inside ``_pick_latest_version``.
    Neither AttributeError nor TypeError is in ``_PARSE_ERRORS`` or
    ``HTTPX_ERRORS``, so both escaped the provider entirely.
    """

    @pytest.mark.parametrize("payload", [None, 5, "a string", [1, 2, 3], True])
    @pytest.mark.asyncio
    async def test_get_paper_does_not_raise(self, monkeypatch, payload):
        # Both the bioRxiv call and the medRxiv fallback get the bad payload.
        stub_json_responses(monkeypatch, payload, payload, provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" in result, f"{payload!r} escaped the error contract"

    @pytest.mark.asyncio
    async def test_collection_of_non_dicts_does_not_raise(self, monkeypatch):
        bad = {"collection": [1, 2, "three"]}
        stub_json_responses(monkeypatch, bad, bad, provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" in result

    @pytest.mark.asyncio
    async def test_null_server_field_does_not_raise(self, monkeypatch):
        # `raw.get("server", "").lower()` returned None for a present-but-null
        # key; the sibling `published` field already handled this correctly.
        payload = {
            "collection": [
                {
                    "doi": "10.1101/2024.01.01.573838",
                    "title": "T",
                    "authors": "Doe, J.",
                    "date": "2024-01-01",
                    "version": "1",
                    "server": None,
                }
            ]
        }
        stub_json_responses(monkeypatch, payload, provider=biorxiv)

        result = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" not in result
        assert result["title"] == "T"

    @pytest.mark.parametrize("payload", [None, 5, [1, 2, 3]])
    @pytest.mark.asyncio
    async def test_malformed_payload_is_not_negative_cached(self, monkeypatch, payload):
        good = {
            "collection": [
                {
                    "doi": "10.1101/2024.01.01.573838",
                    "title": "Real Paper",
                    "authors": "Doe, J.",
                    "date": "2024-01-01",
                    "version": "1",
                    "server": "biorxiv",
                }
            ]
        }
        stub_json_responses(monkeypatch, payload, payload, good, provider=biorxiv)

        first = await biorxiv.get_paper("10.1101/2024.01.01.573838")
        second = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" in first
        assert second.get("title") == "Real Paper", "a bad shape poisoned the cache"


# ---------------------------------------------------------------------------
# What counts as evidence of "not found"
# ---------------------------------------------------------------------------

_DOI = "10.1101/2024.01.01.573838"
_EMPTY: dict = {"collection": []}

# Valid JSON of the wrong *shape* — distinct from `_BAD_JSON`, which doesn't
# parse at all and so never reaches `_collection_of`. This is the body that
# makes `_collection_of` answer None: an anomalous 200 that says nothing about
# whether the DOI exists.
_WRONG_SHAPE: dict = {"messages": [{"status": "no posts found"}]}


def _negative_entry():
    return cache.get_negative(biorxiv.NAMESPACE, "papers", biorxiv.canonical_key(_DOI))


class TestNotFoundNeedsBothServers:
    """A definitive miss needs *both* servers to have answered well-formed.

    Nothing in the shared 10.1101/ prefix tells bioRxiv from medRxiv, so a
    "not found" is only established once each has returned a well-formed empty
    collection. If either returned garbage nothing was established, and
    negative-caching would file a live preprint as absent for the hour.
    """

    @pytest.mark.asyncio
    async def test_both_empty_is_a_definitive_miss(self, monkeypatch):
        stub_json_responses(monkeypatch, _EMPTY, _EMPTY, provider=biorxiv)

        result = await biorxiv.get_paper(_DOI)

        assert result["not_found"] is True
        assert "retryable" not in result
        assert _negative_entry() is not None
        assert _negative_entry()["not_found"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first", "second"),
        [(_EMPTY, _WRONG_SHAPE), (_WRONG_SHAPE, _EMPTY), (_WRONG_SHAPE, _WRONG_SHAPE)],
        ids=["medrxiv-wrong-shape", "biorxiv-wrong-shape", "both-wrong-shape"],
    )
    async def test_one_wrong_shape_reply_leaves_it_retryable(self, monkeypatch, first, second):
        calls = stub_json_responses(monkeypatch, first, second, provider=biorxiv)

        result = await biorxiv.get_paper(_DOI)

        assert result["retryable"] is True
        assert "not_found" not in result
        assert _negative_entry() is None, "an anomalous body must not be cached as absent"

        before = len(calls)
        await biorxiv.get_paper(_DOI)
        assert len(calls) > before, "nothing was cached; a retry re-fetches"

    @pytest.mark.asyncio
    async def test_a_wrong_shape_biorxiv_reply_still_lets_medrxiv_answer(self, monkeypatch):
        # The documented fallback: an anomalous first response is not fatal,
        # because medRxiv may still answer cleanly on the same call.
        med = _collection(title="A Medical Study", server="medRxiv")
        calls = stub_json_responses(monkeypatch, _WRONG_SHAPE, med, provider=biorxiv)

        result = await biorxiv.get_paper(_DOI)

        assert len(calls) == 2
        assert result["title"] == "A Medical Study"
        assert result["server"] == "medrxiv"

    @pytest.mark.asyncio
    async def test_a_biorxiv_hit_never_touches_medrxiv(self, monkeypatch):
        calls = stub_json_responses(monkeypatch, _collection(), provider=biorxiv)

        await biorxiv.get_paper(_DOI)

        assert len(calls) == 1


class TestHttpErrors:
    """An unknown DOI is a 200 with an empty collection here, so a real HTTP
    status (even 404) is a server problem rather than an answer about the paper.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 500, 503])
    async def test_a_status_error_is_retryable_and_uncached(self, monkeypatch, status):
        stub_json_responses(monkeypatch, _Resp(status, {"collection": []}), provider=biorxiv)

        result = await biorxiv.get_paper(_DOI)

        assert "error" in result
        assert result.get("not_found") is not True
        assert _negative_entry() is None


class TestRequestPath:
    @pytest.mark.asyncio
    async def test_it_asks_both_servers_in_order(self, monkeypatch):
        calls = stub_json_responses(monkeypatch, _EMPTY, _EMPTY, provider=biorxiv)

        await biorxiv.get_paper(_DOI)

        assert [str(r.url) for r in calls] == [
            f"https://api.biorxiv.org/details/biorxiv/{_DOI}/na/json",
            f"https://api.biorxiv.org/details/medrxiv/{_DOI}/na/json",
        ]

    @pytest.mark.asyncio
    async def test_a_reserved_character_cannot_split_the_path(self, monkeypatch):
        # `doinorm.normalize` keeps a literal `#`/`?` in a bare DOI. Unquoted, the
        # first truncates the request at the fragment and the second turns the
        # rest of the path into a query string — either way we ask about a
        # different record than the caller named.
        calls = stub_json_responses(monkeypatch, _EMPTY, _EMPTY, provider=biorxiv)

        await biorxiv.get_paper("10.1101/2024.01.01.573838#fig2")

        url = str(calls[0].url)
        assert url.endswith("/details/biorxiv/10.1101/2024.01.01.573838%23fig2/na/json")
        assert calls[0].url.fragment == ""

    @pytest.mark.asyncio
    async def test_the_doi_s_own_slash_stays_literal(self, monkeypatch):
        calls = stub_json_responses(monkeypatch, _collection(), provider=biorxiv)

        await biorxiv.get_paper(_DOI)

        assert "/10.1101/2024.01.01.573838/na/json" in str(calls[0].url)


class TestPathTraversalIsRefused:
    """The DOI is a middle path segment, so a `.`/`..` or empty one shortens
    `/details/{server}/{doi}/na/json` to the endpoint's interval/cursor form —
    a live route whose collection would cache as this DOI's paper."""

    @pytest.mark.parametrize(
        "doi",
        [
            "10.1101/..",
            "10.1101/x/..",
            "10.1101/2024.01.01.573838/../../na",
            "10.1101/.",
            "10.1101/",
            "",
            "   ",
            "doi:",
        ],
    )
    @pytest.mark.asyncio
    async def test_it_is_refused_before_any_request(self, monkeypatch, doi):
        # A live-looking collection, so a leaked request would cache a paper.
        calls = stub_json_responses(monkeypatch, _collection(), _collection(), provider=biorxiv)

        result = await biorxiv.get_paper(doi)

        assert result["not_found"] is True
        assert calls == []

    @pytest.mark.parametrize("doi", ["10.1101/..", "10.1101/", ""])
    @pytest.mark.asyncio
    async def test_the_refusal_is_uncached(self, monkeypatch, doi):
        # No request was spent, so nothing was learned worth caching.
        stub_json_responses(monkeypatch, _collection(), provider=biorxiv)
        canonical = biorxiv.canonical_key(doi)

        await biorxiv.get_paper(doi)

        assert cache.get(biorxiv.NAMESPACE, "papers", canonical) is None
        assert cache.get_negative(biorxiv.NAMESPACE, "papers", canonical) is None

    @pytest.mark.asyncio
    async def test_the_router_really_sends_these_here(self):
        # `is_biorxiv_doi` is a bare prefix test, so these really do route here.
        from academic_tools_mcp import manual

        assert biorxiv.is_biorxiv_doi("10.1101/x/..") is True
        assert manual.resolve_target("10.1101/x/..")["namespace"] == biorxiv.NAMESPACE


class TestPdfUrlIsBuiltFromAnUntrustedBody:
    """The record's `doi` is upstream's string, not the caller's argument.

    `_get_details` percent-encodes and re-checks the DOI it puts in the API path,
    but `pdf_url` was interpolated raw from the response — and that URL is handed
    straight to `stream_to_file`, so a `..` segment or a space in a field upstream
    controls reached the content host verbatim.
    """

    @pytest.mark.parametrize(
        "doi",
        [
            "10.1101/../../evil",
            "10.1101/x/../y",
            "10.1101//x",
        ],
        ids=["dot-dot-segments", "interior-dot-dot", "empty-segment"],
    )
    @pytest.mark.asyncio
    async def test_a_url_that_would_not_name_this_paper_is_not_built(self, monkeypatch, doi):
        """A `.`/`..` or empty segment resolves the path somewhere else entirely."""
        stub_json_responses(monkeypatch, _collection(doi=doi), provider=biorxiv)

        paper = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert paper["pdf_url"] is None

    @pytest.mark.parametrize(
        ("doi", "expected_path"),
        [
            ("10.1101/2024.01.01.5738?38", "10.1101/2024.01.01.5738%3F38v1.full.pdf"),
            ("10.1101/2024.01.01.5738#38", "10.1101/2024.01.01.5738%2338v1.full.pdf"),
            ("10.1101/2024.01.01 573838", "10.1101/2024.01.01%20573838v1.full.pdf"),
        ],
        ids=["question-mark", "fragment", "space"],
    )
    @pytest.mark.asyncio
    async def test_a_reserved_character_is_encoded_not_left_to_truncate_the_path(
        self, monkeypatch, doi, expected_path
    ):
        """The DOI's own slash stays structure; a bare `?` would cut the path short."""
        stub_json_responses(monkeypatch, _collection(doi=doi), provider=biorxiv)

        paper = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert paper["pdf_url"] == f"https://www.biorxiv.org/content/{expected_path}"

    @pytest.mark.parametrize("doi", ["", "   ", None])
    @pytest.mark.asyncio
    async def test_a_missing_doi_falls_back_to_the_one_asked_for(self, monkeypatch, doi):
        """The caller's DOI already passed `_get_details`' checks, so it is the safe default."""
        stub_json_responses(monkeypatch, _collection(doi=doi), provider=biorxiv)

        paper = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert paper["pdf_url"] == (
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v1.full.pdf"
        )

    @pytest.mark.asyncio
    async def test_a_refused_url_is_a_definitive_download_failure(self, monkeypatch):
        """`download_pdf` already words this case; it must reach that branch, not a crash."""
        stub_json_responses(monkeypatch, _collection(doi="10.1101/../../evil"), provider=biorxiv)

        result = await biorxiv.download_pdf("10.1101/2024.01.01.573838")

        assert result["retryable"] is False
        assert "No PDF URL found" in result["error"]


class TestDetailsFieldsAreShapeGuarded:
    """Every field `_parse_paper` reads comes from untyped JSON.

    `authors` reached `.split` directly, so a list there raised `AttributeError` —
    in neither `_PARSE_ERRORS` nor `HTTPX_ERRORS`, so it escaped the provider
    instead of surfacing as `{error, retryable}`.
    """

    @pytest.mark.parametrize(
        "overrides",
        [
            {"authors": ["Fujii, S.", "Ito, K."]},
            {"authors": 42},
            {"authors": None},
            {"title": {"text": "A Great Discovery"}},
            {"abstract": 7},
            {"version": ["1"]},
            {"server": 3},
            {"published": 0},
        ],
        ids=[
            "authors-list",
            "authors-int",
            "authors-null",
            "title-dict",
            "abstract-int",
            "version-list",
            "server-int",
            "published-int",
        ],
    )
    @pytest.mark.asyncio
    async def test_a_wrong_typed_field_degrades_instead_of_raising(self, monkeypatch, overrides):
        stub_json_responses(monkeypatch, _collection(**overrides), provider=biorxiv)

        paper = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert "error" not in paper, paper
        assert isinstance(paper["authors"], list)
        assert isinstance(paper["title"], str)
        assert isinstance(paper["abstract"], str)

    @pytest.mark.asyncio
    async def test_a_wrong_typed_version_still_names_a_revision(self, monkeypatch):
        """The version reaches the PDF path, so it falls back rather than vanishing."""
        stub_json_responses(monkeypatch, _collection(version=["2"]), provider=biorxiv)

        paper = await biorxiv.get_paper("10.1101/2024.01.01.573838")

        assert paper["version"] == "1"
        assert paper["pdf_url"].endswith("573838v1.full.pdf")

    @pytest.mark.parametrize("bad", [None, "", "   ", 42, ["x"], True])
    def test_nullable_string_fields_fold_blank_and_wrong_types_to_none(self, bad):
        """Every nullable string field in `_parse_paper` goes through `_text_or_none`,
        matching `_parse_versions` on `date` and `license`."""
        fields = (
            "author_corresponding",
            "author_corresponding_institution",
            "date",
            "type",
            "license",
            "category",
            "jatsxml",
        )
        raw = {**_SAMPLE_RAW, **dict.fromkeys(fields, bad)}
        parsed = biorxiv._parse_paper(raw)
        versions = biorxiv._parse_versions([raw])

        for field in fields:
            assert parsed[field] is None
        assert parsed["date"] == versions[0]["date"] is None
        assert parsed["license"] == versions[0]["license"] is None


class TestGetPaperKeying:
    @pytest.mark.asyncio
    async def test_two_spellings_share_one_entry(self, monkeypatch):
        calls = stub_json_responses(monkeypatch, _collection(), provider=biorxiv)

        await biorxiv.get_paper(_DOI)
        await biorxiv.get_paper(f"https://www.BIORXIV.org/content/{_DOI}v2.full.pdf")

        assert len(calls) == 1, "one paper, one cache entry, one fetch"


class TestPdfPath:
    def test_it_keys_on_the_canonical_doi(self):
        assert biorxiv.pdf_path(_DOI).name == "10.1101_2024.01.01.573838.pdf"

    def test_every_spelling_names_one_file(self):
        spellings = [
            _DOI,
            f"doi:{_DOI}",
            f"https://doi.org/{_DOI}",
            f"HTTPS://WWW.BIORXIV.ORG/content/{_DOI}v3.full.pdf",
        ]
        assert len({biorxiv.pdf_path(s) for s in spellings}) == 1

    def test_it_lands_in_the_provider_namespace(self):
        assert biorxiv.pdf_path(_DOI).parent.parent.name == biorxiv.NAMESPACE


class TestDownloadPdfMetadataBranches:
    @pytest.mark.asyncio
    async def test_a_metadata_error_is_returned_untouched(self, monkeypatch):
        stub_json_responses(monkeypatch, _EMPTY, _EMPTY, provider=biorxiv)

        result = await biorxiv.download_pdf(_DOI)

        assert result["error"] == f"No paper found for DOI: {_DOI}"
        assert not biorxiv.pdf_path(_DOI).exists()

    @pytest.mark.asyncio
    async def test_a_transient_metadata_error_is_not_cached_as_a_failed_download(self, monkeypatch):
        stub_json_responses(monkeypatch, _BAD_JSON, _BAD_JSON, provider=biorxiv)

        result = await biorxiv.download_pdf(_DOI)

        assert result["retryable"] is True
        canonical = biorxiv.canonical_key(_DOI)
        assert cache.get_negative(biorxiv.NAMESPACE, "downloads", canonical) is None

    @pytest.mark.asyncio
    async def test_an_entry_with_no_doi_still_builds_a_pdf_url(self, monkeypatch):
        # `_parse_paper` falls back to the requested DOI, so a record missing
        # its own `doi` doesn't yield `.../content/v1.full.pdf` — a URL that
        # names no paper.
        stub_json_responses(monkeypatch, {"collection": [{"version": "2"}]}, provider=biorxiv)

        paper = await biorxiv.get_paper(_DOI)

        assert paper["doi"] == _DOI
        assert paper["pdf_url"] == f"https://www.biorxiv.org/content/{_DOI}v2.full.pdf"

    @pytest.mark.asyncio
    async def test_a_record_with_no_pdf_url_is_a_definitive_failure(self, monkeypatch):
        async def _no_url(doi, *, force_refresh=False):
            return {"doi": doi, "pdf_url": None}

        monkeypatch.setattr(biorxiv, "get_paper", _no_url)

        result = await biorxiv.download_pdf(_DOI)

        assert result["retryable"] is False
        canonical = biorxiv.canonical_key(_DOI)
        assert cache.get_negative(biorxiv.NAMESPACE, "downloads", canonical) is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("force", [False, True])
    async def test_force_refresh_reaches_the_metadata_lookup(self, monkeypatch, force):
        # A forced re-download must not build its URL from the stale version
        # number it was asked to replace.
        seen = {}

        async def _fake_get_paper(doi, *, force_refresh=False):
            seen["force_refresh"] = force_refresh
            return {"error": "stop here"}

        monkeypatch.setattr(biorxiv, "get_paper", _fake_get_paper)

        await biorxiv.download_pdf(_DOI, force_refresh=force)

        assert seen["force_refresh"] is force


class TestContentHostPacing:
    @pytest.mark.asyncio
    async def test_the_content_gap_is_waited_out_before_the_pdf_stream(self, monkeypatch):
        order: list[str] = []

        async def _fake_get_paper(doi, *, force_refresh=False):
            return {"doi": doi, "pdf_url": f"https://www.biorxiv.org/content/{doi}v1.full.pdf"}

        async def _fake_wait():
            order.append("gap")

        async def _fake_stream(*args, **kwargs):
            order.append("stream")
            return {"error": "stop here", "retryable": True}

        monkeypatch.setattr(biorxiv, "get_paper", _fake_get_paper)
        monkeypatch.setattr(biorxiv._content_gap, "wait", _fake_wait)
        monkeypatch.setattr(biorxiv.streaming, "stream_to_file", _fake_stream)

        await biorxiv.download_pdf(_DOI)

        assert order == ["gap", "stream"]

    @pytest.mark.asyncio
    async def test_a_refused_gap_is_an_error_dict_not_an_exception(self, monkeypatch):
        """A stacked caller gets the retryable error dict, not a raw backpressure raise."""

        async def _fake_get_paper(doi, *, force_refresh=False):
            return {"doi": doi, "pdf_url": f"https://www.biorxiv.org/content/{doi}v1.full.pdf"}

        async def _refuse():
            raise http.LocalBackpressureError(
                biorxiv.LABEL, pending=5, max_pending=5, min_gap_seconds=3.0
            )

        async def _fake_stream(*args, **kwargs):
            raise AssertionError("streamed despite a refused gap")

        monkeypatch.setattr(biorxiv, "get_paper", _fake_get_paper)
        monkeypatch.setattr(biorxiv._content_gap, "wait", _refuse)
        monkeypatch.setattr(biorxiv.streaming, "stream_to_file", _fake_stream)

        result = await biorxiv.download_pdf(_DOI)

        assert result["retryable"] is True
        assert biorxiv.LABEL in result["error"]
        # Retryable: a negative entry would serve the refusal back on retry.
        assert cache.get_negative(biorxiv.NAMESPACE, biorxiv._NEG_ENTITY, _DOI) is None

    def test_the_content_gap_is_stricter_than_the_api_gap(self):
        assert biorxiv._content_gap.min_gap_seconds > biorxiv._throttle.min_gap_seconds
        assert biorxiv._content_gap.throttle is biorxiv._throttle


_PUBS = {
    "messages": [{"status": "ok"}],
    "collection": [
        {
            "preprint_doi": "10.1101/2024.01.01.573838",
            "published_doi": "10.1038/s41586-024-00001-1",
            "published_journal": "Nature",
            "preprint_platform": "bioRxiv",
            "published_date": "2024-06-01",
        }
    ],
}

_NO_PUBS = {"messages": [{"status": "no articles found"}], "collection": []}


class TestParsePublication:
    def test_fields(self):
        assert biorxiv._parse_publication(_PUBS["collection"][0]) == {
            "published_doi": "10.1038/s41586-024-00001-1",
            "published_journal": "Nature",
            "published_date": "2024-06-01",
        }

    @pytest.mark.parametrize("value", [None, "", "   ", 7, ["Nature"]])
    def test_blank_or_non_string_fields_are_none(self, value):
        parsed = biorxiv._parse_publication({"published_journal": value})
        assert parsed["published_journal"] is None


class TestGetPublication:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("server", ["biorxiv", "medrxiv"])
    async def test_asks_the_named_server(self, monkeypatch, server):
        calls = stub_routes(monkeypatch, {"/pubs/": _PUBS}, provider=biorxiv)

        result = await biorxiv.get_publication(_DOI, server)

        assert result["published_journal"] == "Nature"
        assert calls[0].url.path == f"/pubs/{server}/{_DOI}/na/json"

    @pytest.mark.asyncio
    async def test_an_unknown_server_label_asks_biorxiv(self, monkeypatch):
        calls = stub_routes(monkeypatch, {"/pubs/": _PUBS}, provider=biorxiv)

        await biorxiv.get_publication(_DOI, "bioRxiv ")

        assert calls[0].url.path.startswith("/pubs/biorxiv/")

    @pytest.mark.asyncio
    async def test_an_empty_collection_is_a_negative_cached_miss(self, monkeypatch):
        calls = stub_routes(monkeypatch, {"/pubs/": _NO_PUBS}, provider=biorxiv)

        result = await biorxiv.get_publication(_DOI, "biorxiv")
        await biorxiv.get_publication(_DOI, "biorxiv")

        assert result["not_found"] is True
        assert (
            cache.get_negative(biorxiv.NAMESPACE, "pubs", biorxiv.canonical_key(_DOI)) is not None
        )
        assert len(calls) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("payload", [{"collection": "nope"}, [], _BAD_JSON])
    async def test_a_wrong_shape_is_transient_and_uncached(self, monkeypatch, payload):
        stub_routes(monkeypatch, {"/pubs/": payload}, provider=biorxiv)

        result = await biorxiv.get_publication(_DOI, "biorxiv")

        assert result["retryable"] is True
        canonical = biorxiv.canonical_key(_DOI)
        assert cache.get_negative(biorxiv.NAMESPACE, "pubs", canonical) is None
        assert cache.get(biorxiv.NAMESPACE, "pubs", canonical) is None

    @pytest.mark.asyncio
    async def test_an_empty_path_segment_is_refused_without_a_request(self, monkeypatch):
        calls = stub_routes(monkeypatch, {"/pubs/": _PUBS}, provider=biorxiv)

        result = await biorxiv.get_publication("10.1101/", "biorxiv")

        assert result["not_found"] is True
        assert calls == []


class TestGetPaperMergesPublication:
    @pytest.mark.asyncio
    async def test_a_published_record_gains_journal_and_date(self, monkeypatch):
        stub_routes(
            monkeypatch,
            {"/details/": _collection(published="10.1038/s41586-024-00001-1"), "/pubs/": _PUBS},
            provider=biorxiv,
        )

        paper = await biorxiv.get_paper(_DOI)

        assert paper["published_journal"] == "Nature"
        assert paper["published_date"] == "2024-06-01"

    @pytest.mark.asyncio
    async def test_an_unpublished_record_never_asks_pubs(self, monkeypatch):
        calls = stub_routes(monkeypatch, {"/details/": _collection()}, provider=biorxiv)

        paper = await biorxiv.get_paper(_DOI)

        assert [c.url.path.split("/")[1] for c in calls] == ["details"]
        assert paper["published_journal"] is None
        assert paper["published_date"] is None

    @pytest.mark.asyncio
    async def test_pubs_asks_the_records_own_server(self, monkeypatch):
        calls = stub_routes(
            monkeypatch,
            {
                "/details/": _collection(server="medRxiv", published="10.1038/x"),
                "/pubs/": _PUBS,
            },
            provider=biorxiv,
        )

        await biorxiv.get_paper(_DOI)

        assert calls[-1].url.path.startswith("/pubs/medrxiv/")

    @pytest.mark.asyncio
    async def test_a_pubs_failure_leaves_nulls_and_is_not_frozen_into_the_record(self, monkeypatch):
        stub_routes(
            monkeypatch,
            {"/details/": _collection(published="10.1038/x"), "/pubs/": _Resp(503, {})},
            provider=biorxiv,
        )

        paper = await biorxiv.get_paper(_DOI)

        assert "error" not in paper
        assert paper["published_journal"] is None
        cached = cache.get(biorxiv.NAMESPACE, "papers", biorxiv.canonical_key(_DOI))
        assert "published_journal" not in cached

        stub_routes(
            monkeypatch,
            {"/details/": _collection(published="10.1038/x"), "/pubs/": _PUBS},
            provider=biorxiv,
        )
        assert (await biorxiv.get_paper(_DOI))["published_journal"] == "Nature"

    @pytest.mark.asyncio
    async def test_force_refresh_reaches_pubs(self, monkeypatch):
        calls = stub_routes(
            monkeypatch,
            {"/details/": _collection(published="10.1038/x"), "/pubs/": _PUBS},
            provider=biorxiv,
        )

        await biorxiv.get_paper(_DOI)
        await biorxiv.get_paper(_DOI, force_refresh=True)

        assert [c.url.path.split("/")[1] for c in calls] == ["details", "pubs", "details", "pubs"]

    @pytest.mark.asyncio
    async def test_a_details_error_skips_pubs(self, monkeypatch):
        calls = stub_routes(monkeypatch, {"/details/": _EMPTY}, provider=biorxiv)

        paper = await biorxiv.get_paper(_DOI)

        assert paper["not_found"] is True
        assert all(c.url.path.startswith("/details/") for c in calls)


class TestParseFunding:
    def test_na_is_no_funders(self):
        assert biorxiv._parse_funding(_SAMPLE_RAW) == []

    def test_missing_is_no_funders(self):
        assert biorxiv._parse_funding({}) == []

    def test_a_list_under_the_funder_key(self):
        raw = {
            "funder": [
                {"name": "NIH", "id": "01cwqze88", "id-type": "ROR", "award": "R01 GM000000"},
                {"name": "Wellcome Trust", "id": "029chgv08", "id-type": "ROR", "award": "NA"},
            ]
        }
        assert biorxiv._parse_funding(raw) == [
            {"name": "NIH", "id": "01cwqze88", "id_type": "ROR", "award": "R01 GM000000"},
            {"name": "Wellcome Trust", "id": "029chgv08", "id_type": "ROR", "award": "NA"},
        ]

    def test_a_single_object_under_the_funding_key(self):
        raw = {"funding": {"name": "ERC", "id_type": "ROR"}}
        assert biorxiv._parse_funding(raw) == [
            {"name": "ERC", "id": None, "id_type": "ROR", "award": None}
        ]

    @pytest.mark.parametrize("value", ["NA", 3, None, ["NIH"], [{}], [{"name": "  "}]])
    def test_malformed_or_empty_entries_are_dropped(self, value):
        assert biorxiv._parse_funding({"funder": value}) == []

    def test_parse_paper_carries_funding(self):
        raw = {**_SAMPLE_RAW, "funder": [{"name": "NIH"}]}
        assert biorxiv._parse_paper(raw)["funding"] == [
            {"name": "NIH", "id": None, "id_type": None, "award": None}
        ]


class TestParseVersions:
    def test_oldest_first_with_per_version_license(self):
        collection = [
            {"version": "2", "date": "2024-03-04", "license": "cc_by"},
            {"version": "1", "date": "2024-01-02", "license": "cc_no"},
            {"version": "10", "date": "2024-09-09", "license": "cc_by"},
        ]
        assert biorxiv._parse_versions(collection) == [
            {"version": "1", "date": "2024-01-02", "license": "cc_no"},
            {"version": "2", "date": "2024-03-04", "license": "cc_by"},
            {"version": "10", "date": "2024-09-09", "license": "cc_by"},
        ]

    def test_junk_fields_are_null_not_errors(self):
        assert biorxiv._parse_versions([{"version": None, "date": 5}]) == [
            {"version": None, "date": None, "license": None}
        ]

    @pytest.mark.asyncio
    async def test_get_paper_records_every_version(self, monkeypatch):
        body = {
            "collection": [
                {**_collection()["collection"][0], "version": "1", "date": "2024-01-02"},
                {**_collection()["collection"][0], "version": "2", "date": "2024-03-04"},
            ]
        }
        stub_routes(monkeypatch, {"/details/": body}, provider=biorxiv)

        paper = await biorxiv.get_paper(_DOI)

        assert paper["version"] == "2"
        assert [v["version"] for v in paper["versions"]] == ["1", "2"]


_JATS_URL = "https://www.biorxiv.org/content/early/2024/01/02/2024.01.01.573838.source.xml"
_JATS_BODY = "<article><body><sec><title>Intro</title><p>Text.</p></sec></body></article>"


def _jats_setup(monkeypatch, *responses, jatsxml=_JATS_URL):
    """A record naming ``jatsxml`` and a content host answering ``(status, text)`` in turn."""
    papers_asked: list[bool] = []

    async def fake_get_paper(doi, *, force_refresh=False):
        papers_asked.append(force_refresh)
        return {"doi": doi, "jatsxml": jatsxml}

    monkeypatch.setattr(biorxiv, "get_paper", fake_get_paper)
    requests = stub_text_responses(monkeypatch, *responses, provider=biorxiv)
    return requests, papers_asked


class TestGetJats:
    @pytest.mark.asyncio
    async def test_the_records_jatsxml_is_fetched(self, monkeypatch):
        requests, _ = _jats_setup(monkeypatch, (200, _JATS_BODY))

        result = await biorxiv.get_jats(_DOI)

        assert result == {"markup": _JATS_BODY}
        assert [str(r.url) for r in requests] == [_JATS_URL]

    @pytest.mark.asyncio
    async def test_the_content_gap_is_waited_out_first(self, monkeypatch):
        _jats_setup(monkeypatch, (200, _JATS_BODY))
        waited = []

        async def fake_wait():
            waited.append(1)

        monkeypatch.setattr(biorxiv._content_gap, "wait", fake_wait)

        await biorxiv.get_jats(_DOI)

        assert waited == [1]

    @pytest.mark.asyncio
    async def test_a_refused_gap_is_an_error_dict_not_an_exception(self, monkeypatch):
        """A stacked caller gets bioRxiv's retryable error, not a raw backpressure raise."""
        requests, _ = _jats_setup(monkeypatch, (200, _JATS_BODY))

        async def refuse():
            raise http.LocalBackpressureError(
                biorxiv.LABEL, pending=5, max_pending=5, min_gap_seconds=3.0
            )

        monkeypatch.setattr(biorxiv._content_gap, "wait", refuse)

        result = await biorxiv.get_jats(_DOI)

        assert result["retryable"] is True
        assert biorxiv.LABEL in result["error"]
        assert requests == []
        # Retryable: nothing may be negative-cached, or the retry serves the refusal.
        assert cache.get_negative(biorxiv.NAMESPACE, "jats", biorxiv.canonical_key(_DOI)) is None

    @pytest.mark.asyncio
    async def test_a_404_is_negative_cached(self, monkeypatch):
        requests, _ = _jats_setup(monkeypatch, (404, "gone"))

        result = await biorxiv.get_jats(_DOI)
        again = await biorxiv.get_jats(_DOI)

        assert result == {"error": f"No JATS full text for DOI: {_DOI}", "not_found": True}
        assert again == result
        assert cache.get_negative(biorxiv.NAMESPACE, "jats", biorxiv.canonical_key(_DOI)) == result
        assert len(requests) == 1

    @pytest.mark.asyncio
    async def test_force_refresh_asks_again_after_a_404_and_refreshes_the_record(self, monkeypatch):
        requests, papers_asked = _jats_setup(monkeypatch, (404, ""), (200, _JATS_BODY))

        await biorxiv.get_jats(_DOI)
        result = await biorxiv.get_jats(_DOI, force_refresh=True)

        assert result == {"markup": _JATS_BODY}
        assert len(requests) == 2
        assert papers_asked == [False, True]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "jatsxml",
        [
            None,
            "",
            "NA",
            "http://www.biorxiv.org/content/early/x.source.xml",
            "https://evil.example/content/x.source.xml",
            "https://www.biorxiv.org.evil.example/x.source.xml",
        ],
    )
    async def test_a_url_off_the_content_hosts_is_never_fetched(self, monkeypatch, jatsxml):
        requests, _ = _jats_setup(monkeypatch, (200, _JATS_BODY), jatsxml=jatsxml)

        result = await biorxiv.get_jats(_DOI)

        assert result["not_found"] is True
        assert requests == []

    @pytest.mark.asyncio
    async def test_a_medrxiv_host_is_allowed(self, monkeypatch):
        url = "https://www.medrxiv.org/content/early/2020/09/10/2020.09.09.20191205.source.xml"
        requests, _ = _jats_setup(monkeypatch, (200, _JATS_BODY), jatsxml=url)

        assert await biorxiv.get_jats("10.1101/2020.09.09.20191205") == {"markup": _JATS_BODY}
        assert [str(r.url) for r in requests] == [url]

    @pytest.mark.asyncio
    async def test_a_200_that_is_not_an_article_is_transient_and_uncached(self, monkeypatch):
        _jats_setup(monkeypatch, (200, "<html>Just a moment...</html>"))

        result = await biorxiv.get_jats(_DOI)

        assert result["retryable"] is True
        assert cache.get_negative(biorxiv.NAMESPACE, "jats", biorxiv.canonical_key(_DOI)) is None

    @pytest.mark.asyncio
    async def test_a_cloudflare_rate_limit_is_retryable(self, monkeypatch):
        _jats_setup(monkeypatch, (429, "error code: 1015"))

        result = await biorxiv.get_jats(_DOI)

        assert result["retryable"] is True

    @pytest.mark.asyncio
    async def test_a_body_over_the_byte_cap_is_refused(self, monkeypatch):
        monkeypatch.setenv("MAX_PDF_BYTES", "10")
        _jats_setup(monkeypatch, (200, _JATS_BODY))

        result = await biorxiv.get_jats(_DOI)

        assert result["retryable"] is False
        assert result["max_bytes"] == 10

    @pytest.mark.asyncio
    async def test_a_metadata_error_is_returned_without_a_content_request(self, monkeypatch):
        requests, _ = _jats_setup(monkeypatch, (200, _JATS_BODY))

        async def failing(doi, *, force_refresh=False):
            return {
                "error": "bioRxiv returned a response that could not be parsed.",
                "retryable": True,
            }

        monkeypatch.setattr(biorxiv, "get_paper", failing)

        result = await biorxiv.get_jats(_DOI)

        assert result["retryable"] is True
        assert requests == []


_MEDRXIV_DOI = "10.1101/2020.09.09.20191205"


class TestServerOrder:
    @pytest.mark.parametrize(
        ("doi", "expected"),
        [
            ("10.1101/2024.01.01.573838", ("biorxiv", "medrxiv")),
            ("10.1101/123456", ("biorxiv", "medrxiv")),
            ("10.1101/2020.09.09.20191205", ("medrxiv", "biorxiv")),
            ("10.1101/20191205", ("medrxiv", "biorxiv")),
            # One digit either side of the 8-digit id is not medRxiv's shape.
            ("10.1101/2020.09.09.2019120", ("biorxiv", "medrxiv")),
            ("10.1101/2020.09.09.201912051", ("biorxiv", "medrxiv")),
        ],
    )
    def test_the_likelier_server_comes_first(self, doi, expected):
        assert biorxiv._servers_for(doi) == expected

    @pytest.mark.asyncio
    async def test_a_medrxiv_doi_is_one_request(self, monkeypatch):
        body = _collection(doi=_MEDRXIV_DOI, server="medRxiv")
        calls = stub_json_responses(monkeypatch, body, provider=biorxiv)

        paper = await biorxiv.get_paper(_MEDRXIV_DOI)

        assert paper["server"] == "medrxiv"
        assert [str(r.url) for r in calls] == [
            f"https://api.biorxiv.org/details/medrxiv/{_MEDRXIV_DOI}/na/json"
        ]

    @pytest.mark.asyncio
    async def test_a_medrxiv_shaped_doi_biorxiv_holds_still_resolves(self, monkeypatch):
        calls = stub_json_responses(
            monkeypatch, _EMPTY, _collection(doi=_MEDRXIV_DOI), provider=biorxiv
        )

        paper = await biorxiv.get_paper(_MEDRXIV_DOI)

        assert paper["server"] == "biorxiv"
        assert [r.url.path.split("/")[2] for r in calls] == ["medrxiv", "biorxiv"]

    @pytest.mark.asyncio
    async def test_a_medrxiv_doi_still_needs_both_servers_for_a_miss(self, monkeypatch):
        stub_json_responses(monkeypatch, _EMPTY, _WRONG_SHAPE, provider=biorxiv)

        result = await biorxiv.get_paper(_MEDRXIV_DOI)

        assert result["retryable"] is True
        assert (
            cache.get_negative(biorxiv.NAMESPACE, "papers", biorxiv.canonical_key(_MEDRXIV_DOI))
            is None
        )
