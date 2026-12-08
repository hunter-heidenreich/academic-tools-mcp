"""Tests for entity and auxiliary paper tools in ``tools/paper.py``.

Covers ``get_author``, ``get_institution``, ``get_paper_versions``, and
``get_paper_updates``.
"""

from typing import ClassVar

import pytest

from academic_tools_mcp import server
from academic_tools_mcp.providers import arxiv, biorxiv, crossref, openalex
from academic_tools_mcp.tools import paper
from tests.helpers.provider_fakes import stub_async


class TestGetAuthorForceRefresh:
    """get_author should expose force_refresh like its sibling metadata
    tools — author stats (h_index, cited_by_count) drift on the same
    30-day TTL as works, so an agent must be able to bust the cache.
    """

    @pytest.mark.asyncio
    async def test_force_refresh_passthrough(self, monkeypatch):
        calls = stub_async(
            monkeypatch,
            openalex,
            "get_author",
            {"display_name": "Ada Lovelace", "id": "https://openalex.org/A123"},
        )

        await server.get_author("A123")
        await server.get_author("A123", force_refresh=True)

        assert [kw.get("force_refresh") for _, kw in calls] == [False, True], (
            "get_author must thread force_refresh through to openalex.get_author"
        )


class TestGetAuthorShape:
    @pytest.mark.asyncio
    async def test_projects_stats_topics_and_affiliations(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_author",
            {
                "id": "https://openalex.org/A1",
                "display_name": "Jane Doe",
                "orcid": "https://orcid.org/0000-0001-0000-0000",
                "works_count": 42,
                "cited_by_count": 900,
                "summary_stats": {"h_index": 17, "i10_index": 25, "2yr_mean_citedness": 3.1},
                "last_known_institutions": [
                    {"display_name": "MIT"},
                    {"display_name": None},  # filtered, not rendered as null
                ],
                "topics": [{"display_name": f"T{i}", "count": i} for i in range(7)],
                "affiliations": [
                    {
                        "institution": {"display_name": "MIT", "country_code": "US"},
                        "years": [2021, 2019, 2020],
                    }
                ],
            },
        )
        result = await server.get_author("A1")

        assert result["name"] == "Jane Doe"
        assert result["h_index"] == 17 and result["i10_index"] == 25
        assert result["works_count"] == 42 and result["cited_by_count"] == 900
        assert result["current_institutions"] == ["MIT"]
        assert len(result["top_topics"]) == 5, "capped at 5"
        assert result["top_topics"][0] == {"name": "T0", "count": 0}
        assert result["affiliations"] == [
            {"institution": "MIT", "country_code": "US", "years": [2019, 2020, 2021]}
        ]

    @pytest.mark.asyncio
    async def test_an_all_null_profile_projects_to_empties(self, monkeypatch):
        """OpenAlex nulls keys rather than dropping them, at every level."""
        stub_async(
            monkeypatch,
            openalex,
            "get_author",
            {
                "id": "A1",
                "display_name": None,
                "summary_stats": None,
                "last_known_institutions": None,
                "topics": None,
                "affiliations": None,
            },
        )
        result = await server.get_author("A1")
        assert result["current_institutions"] == []
        assert result["top_topics"] == []
        assert result["affiliations"] == []
        assert result["h_index"] is None

    @pytest.mark.asyncio
    async def test_error_carries_the_chaining_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_author",
            {"error": "No author found for ID: nope", "not_found": True},
        )
        result = await server.get_author("nope")
        assert "get_paper_authors" in result["suggestion"]
        assert result["not_found"] is True


class TestGetInstitutionShape:
    @staticmethod
    def _institution(**over):
        return {
            "id": "https://openalex.org/I27837315",
            "display_name": "University of Michigan",
            "ror": "https://ror.org/00jmfr291",
            "country_code": "US",
            "type": "education",
            "homepage_url": "https://www.umich.edu",
            "works_count": 993484,
            "cited_by_count": 67912675,
            "summary_stats": {"h_index": 1200, "i10_index": 400000},
            "geo": {"city": "Ann Arbor", "region": "Michigan"},
            "display_name_acronyms": ["UMich"],
            "display_name_alternatives": ["University of Michigan–Ann Arbor"],
            "lineage": ["https://openalex.org/I27837315"],
            **over,
        }

    @pytest.mark.asyncio
    async def test_projects_the_lean_slice(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_institution", self._institution())

        result = await server.get_institution("I27837315")

        assert result["name"] == "University of Michigan"
        assert result["ror"] == "https://ror.org/00jmfr291"
        assert result["city"] == "Ann Arbor"
        assert result["h_index"] == 1200
        assert result["alternative_names"] == ["UMich", "University of Michigan–Ann Arbor"]
        # The raw record is megabytes of counts_by_year / topic_share; none of it leaks.
        assert "counts_by_year" not in result
        assert "topic_share" not in result

    @pytest.mark.asyncio
    async def test_lineage_excludes_the_institution_itself(self, monkeypatch):
        """Lineage includes self; what an agent wants is the university above a campus."""
        stub_async(
            monkeypatch,
            openalex,
            "get_institution",
            self._institution(
                id="https://openalex.org/I999",
                lineage=["https://openalex.org/I999", "https://openalex.org/I27837315"],
            ),
        )

        result = await server.get_institution("I999")

        assert result["parent_institutions"] == ["https://openalex.org/I27837315"]

    @pytest.mark.asyncio
    async def test_a_sparse_record_nulls_rather_than_raises(self, monkeypatch):
        stub_async(monkeypatch, openalex, "get_institution", {"id": "https://openalex.org/I1"})

        result = await server.get_institution("I1")

        assert result["name"] is None
        assert result["city"] is None
        assert result["alternative_names"] == []
        assert result["parent_institutions"] == []

    @pytest.mark.asyncio
    async def test_force_refresh_passthrough(self, monkeypatch):
        calls = stub_async(
            monkeypatch, openalex, "get_institution", {"id": "https://openalex.org/I1"}
        )

        await server.get_institution("I1")
        await server.get_institution("I1", force_refresh=True)

        assert [kw.get("force_refresh") for _, kw in calls] == [False, True]

    @pytest.mark.asyncio
    async def test_an_error_carries_a_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "get_institution",
            {"error": "No institution found for ID: I9", "not_found": True},
        )

        result = await server.get_institution("I9")

        assert "suggestion" in result


class TestGetPaperVersions:
    _RECORD: ClassVar[dict] = {
        "arxiv_id": "1706.03762",
        "submitter": "Llion Jones",
        "license": "http://arxiv.org/licenses/nonexclusive-distrib/1.0/",
        "versions": [
            {"version": "v1", "date": "2017-06-12T17:57:34Z", "size": "1102kb"},
            {"version": "v2", "date": "2017-06-19T16:49:45Z", "size": "1124kb"},
        ],
    }

    @pytest.mark.asyncio
    async def test_the_record_is_returned_with_its_count(self, monkeypatch):
        calls = stub_async(monkeypatch, arxiv, "get_versions", self._RECORD)

        result = await server.get_paper_versions("arXiv:1706.03762v2")

        assert result == {
            "_source": "arxiv",
            "_canonical_id": "1706.03762",
            **self._RECORD,
            "version_count": 2,
        }
        assert [args[0] for args, _ in calls] == ["arXiv:1706.03762v2"]

    @pytest.mark.parametrize("identifier", ["10.1038/nature12373", "pmid:20079334", "P16-1160"])
    @pytest.mark.asyncio
    async def test_a_non_preprint_identifier_is_refused_without_a_request(
        self, monkeypatch, identifier
    ):
        async def no_request(*args, **kwargs):
            raise AssertionError("a non-preprint identifier must not reach a provider")

        monkeypatch.setattr(arxiv, "get_versions", no_request)
        monkeypatch.setattr(biorxiv, "get_paper", no_request)

        result = await server.get_paper_versions(identifier)

        assert "Not an arXiv ID or bioRxiv/medRxiv DOI" in result["error"]
        assert "search_arxiv" in result["suggestion"]
        # Unflagged would read as "unknown", not "can never work".
        assert result["not_found"] is True
        assert "retryable" not in result

    @pytest.mark.asyncio
    async def test_a_provider_error_keeps_its_verdict_and_gains_a_suggestion(self, monkeypatch):
        stub_async(
            monkeypatch,
            arxiv,
            "get_versions",
            {"error": "No paper found for arXiv ID: 2301.99999", "not_found": True},
        )

        result = await server.get_paper_versions("2301.99999")

        assert result["not_found"] is True
        assert result["suggestion"] == paper._METADATA_HINT_BY_SOURCE["arxiv"]

    @pytest.mark.asyncio
    async def test_a_biorxiv_doi_reads_the_details_record(self, monkeypatch):
        calls = stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            {
                "doi": "10.1101/2024.01.01.573838",
                "server": "biorxiv",
                "license": "cc_by",
                "versions": [
                    {"version": "1", "date": "2024-01-02", "license": "cc_no"},
                    {"version": "2", "date": "2024-03-04", "license": "cc_by"},
                ],
            },
        )

        async def no_arxiv(*args, **kwargs):
            raise AssertionError("a bioRxiv DOI must not reach arXiv")

        monkeypatch.setattr(arxiv, "get_versions", no_arxiv)

        result = await server.get_paper_versions(
            "https://www.biorxiv.org/content/10.1101/2024.01.01.573838v2", force_refresh=True
        )

        assert result == {
            "_source": "biorxiv",
            "_canonical_id": "10.1101/2024.01.01.573838",
            "doi": "10.1101/2024.01.01.573838",
            "server": "biorxiv",
            "submitter": None,
            "license": "cc_by",
            "versions": [
                {"version": "1", "date": "2024-01-02", "license": "cc_no"},
                {"version": "2", "date": "2024-03-04", "license": "cc_by"},
            ],
            "version_count": 2,
        }
        assert calls[0][1]["force_refresh"] is True

    @pytest.mark.asyncio
    async def test_a_record_cached_before_versions_existed_reports_none(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            lambda doi, **kw: {"doi": doi, "server": "biorxiv", "license": "cc_by"},
        )

        result = await server.get_paper_versions("10.1101/2024.01.01.573838")

        assert result["versions"] == []
        assert result["version_count"] == 0

    @pytest.mark.asyncio
    async def test_a_biorxiv_error_gains_the_biorxiv_hint(self, monkeypatch):
        stub_async(
            monkeypatch,
            biorxiv,
            "get_paper",
            {
                "error": "bioRxiv returned a response that could not be parsed.",
                "retryable": True,
            },
        )

        result = await server.get_paper_versions("10.1101/2024.01.01.573838")

        assert result["retryable"] is True
        assert result["suggestion"] == paper._METADATA_HINT_BY_SOURCE["biorxiv"]


_RETRACTED_WORK = {
    "DOI": "10.1016/s0140-6736(97)11096-0",
    "updated-by": [
        {
            "DOI": "10.1016/s0140-6736(04)15715-2",
            "type": "correction",
            "label": "Correction",
            "source": "retraction-watch",
            "updated": {"date-parts": [[2004, 3, 6]]},
        },
        {
            "DOI": "10.1016/s0140-6736(10)60175-4",
            "type": "retraction",
            "label": "Retraction",
            "source": "retraction-watch",
            "updated": {"date-parts": [[2010, 2, 6]]},
        },
    ],
}


def _stub_work(monkeypatch, work):
    """Answer every crossref.get_work with ``work``, recording the DOIs asked for."""
    return stub_async(monkeypatch, crossref, "get_work", work)


class TestGetPaperUpdates:
    @pytest.mark.asyncio
    async def test_a_retracted_paper_says_so(self, monkeypatch):
        _stub_work(monkeypatch, _RETRACTED_WORK)

        result = await server.get_paper_updates("10.1016/S0140-6736(97)11096-0")

        assert result["retracted"] is True
        assert [u["type"] for u in result["updates"]] == ["correction", "retraction"]

    @pytest.mark.asyncio
    async def test_the_notice_carries_its_date_and_source(self, monkeypatch):
        _stub_work(monkeypatch, _RETRACTED_WORK)

        retraction = (await server.get_paper_updates("10.1234/x"))["updates"][1]

        assert retraction["doi"] == "10.1016/s0140-6736(10)60175-4"
        assert retraction["year"] == 2010
        assert retraction["date"] == "2010-02-06"
        assert retraction["source"] == "retraction-watch"
        assert retraction["label"] == "Retraction"
        # The raw date-parts are an implementation detail of the provider reader.
        assert "updated" not in retraction

    @pytest.mark.asyncio
    async def test_a_correction_alone_is_not_a_retraction(self, monkeypatch):
        """`retracted` keys on the update type, not on there being any notice."""
        _stub_work(monkeypatch, {"updated-by": [_RETRACTED_WORK["updated-by"][0]]})

        result = await server.get_paper_updates("10.1234/x")

        assert result["retracted"] is False
        assert len(result["updates"]) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "update_type", ["retraction", "partial_retraction", "withdrawal", "removal"]
    )
    async def test_every_withdrawing_type_sets_the_flag(self, monkeypatch, update_type):
        """Crossmark spells the class four ways and all four are in live data. Keying
        on `retraction` alone answered `retracted: false` for a withdrawn paper — a
        clean bill of health for the one thing this tool exists to catch.
        """
        _stub_work(monkeypatch, {"updated-by": [{"DOI": "10.1234/n", "type": update_type}]})

        assert (await server.get_paper_updates("10.1234/x"))["retracted"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "update_type",
        ["correction", "corrigendum", "erratum", "expression_of_concern", "new_version"],
    )
    async def test_an_amending_type_is_reported_without_the_flag(self, monkeypatch, update_type):
        """The other half of the split: an erratum is not a withdrawal, and an agent
        that read the flag as "any notice" would discard a corrected paper.
        """
        _stub_work(monkeypatch, {"updated-by": [{"DOI": "10.1234/n", "type": update_type}]})

        result = await server.get_paper_updates("10.1234/x")

        assert result["retracted"] is False
        assert [u["type"] for u in result["updates"]] == [update_type]

    @pytest.mark.asyncio
    async def test_a_clean_paper_emits_the_empty_shapes(self, monkeypatch):
        """Symmetric keys: a paginating agent never feature-detects."""
        _stub_work(monkeypatch, {"DOI": "10.1234/x"})

        result = await server.get_paper_updates("10.1234/x")

        assert result["retracted"] is False
        assert result["updates"] == []
        assert result["relations"] == {}

    @pytest.mark.asyncio
    async def test_relations_are_reported(self, monkeypatch):
        _stub_work(
            monkeypatch,
            {"relation": {"is-preprint-of": [{"id-type": "doi", "id": "10.1364/OE.572415"}]}},
        )

        result = await server.get_paper_updates("10.1234/x")

        assert result["relations"] == {"is-preprint-of": ["10.1364/oe.572415"]}

    @pytest.mark.asyncio
    async def test_the_echoed_doi_is_canonical(self, monkeypatch):
        """So every spelling of one paper correlates to a single value."""
        _stub_work(monkeypatch, {"DOI": "10.1234/x"})

        result = await server.get_paper_updates("https://doi.org/10.1234/X")

        assert result["doi"] == "10.1234/x"

    @pytest.mark.asyncio
    async def test_a_non_doi_is_refused_without_a_request(self, monkeypatch):
        calls = _stub_work(monkeypatch, {"DOI": "10.1234/x"})

        result = await server.get_paper_updates("2301.00001")

        assert result["not_found"] is True
        assert "suggestion" in result
        assert calls == []

    @pytest.mark.asyncio
    async def test_a_pmid_trades_for_its_doi_first(self, monkeypatch):
        stub_async(
            monkeypatch,
            openalex,
            "resolve_pmid",
            {"doi": "10.1234/traded", "openalex_id": "W1"},
        )
        calls = _stub_work(monkeypatch, {"DOI": "10.1234/traded"})

        result = await server.get_paper_updates("12345678")

        assert [args[0] for args, _ in calls] == ["10.1234/traded"]
        assert result["doi"] == "10.1234/traded"

    @pytest.mark.asyncio
    async def test_a_provider_error_keeps_its_verdict_and_gains_a_hint(self, monkeypatch):
        _stub_work(monkeypatch, {"error": "No work found on Crossref", "not_found": True})

        result = await server.get_paper_updates("10.1234/missing")

        assert result["not_found"] is True
        assert "suggestion" in result

    @pytest.mark.asyncio
    async def test_force_refresh_passthrough(self, monkeypatch):
        calls = stub_async(monkeypatch, crossref, "get_work", lambda doi, **kw: {"DOI": doi})

        await server.get_paper_updates("10.1234/x")
        await server.get_paper_updates("10.1234/x", force_refresh=True)

        assert [kw.get("force_refresh") for _, kw in calls] == [False, True]
