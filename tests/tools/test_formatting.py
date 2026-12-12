"""Unit tests for :mod:`academic_tools_mcp.tools.formatting`."""

import pytest

from academic_tools_mcp.tools import formatting
from tests.helpers.provider_fakes import make_crossref_work


class TestPaperFormatting:
    def test_arxiv_pdf_url_extracts_pdf_link_or_none(self) -> None:
        assert (
            formatting.arxiv_pdf_url(
                {
                    "links": [
                        {"title": "html", "href": "https://arxiv.org/html/1706.03762"},
                        {"title": "pdf", "href": "https://arxiv.org/pdf/1706.03762v1"},
                    ]
                }
            )
            == "https://arxiv.org/pdf/1706.03762v1"
        )
        assert formatting.arxiv_pdf_url({"links": [{"href": "x", "rel": "alternate"}]}) is None
        assert formatting.arxiv_pdf_url({}) is None
        assert formatting.arxiv_pdf_url({"links": None}) is None
        assert formatting.arxiv_pdf_url({"links": "not-a-list"}) is None
        assert (
            formatting.arxiv_pdf_url({"links": ["not a dict", {"title": "pdf", "href": "u"}]})
            == "u"
        )

    def test_format_arxiv_omits_followed_published(self) -> None:
        arxiv_meta = formatting.format_arxiv_metadata(
            {"id": "http://arxiv.org/abs/1706.03762v1", "title": "Attention"},
            "1706.03762",
        )
        assert "followed_published" not in arxiv_meta

    def test_format_openalex_and_crossref_share_metadata_key_set(self) -> None:
        oa_meta = formatting.format_openalex_metadata(
            {"title": "Paper", "doi": "https://doi.org/10.1038/x"},
            "10.1038/x",
        )
        cr_meta = formatting.format_crossref_metadata(
            {"title": ["Paper"], "DOI": "10.1038/x"},
            "10.1038/x",
        )
        assert set(oa_meta.keys()) == set(cr_meta.keys())

    def test_format_openalex_via_preprint(self) -> None:
        via_bio = formatting.format_openalex_via_preprint(
            {"title": "Journal", "doi": "https://doi.org/10.1038/j"},
            "10.1038/j",
            source="openalex_via_biorxiv",
            preprint_key="preprint_doi",
            preprint="10.1101/2020.01.01.123456",
        )
        assert via_bio["_source"] == "openalex_via_biorxiv"
        assert via_bio["preprint_doi"] == "10.1101/2020.01.01.123456"
        assert via_bio["followed_published"] is True

        via_arxiv = formatting.format_openalex_via_preprint(
            {"title": "Journal", "doi": "https://doi.org/10.1038/j"},
            "10.1038/j",
            source="openalex_via_arxiv",
            preprint_key="preprint_arxiv_id",
            preprint="1706.03762",
        )
        assert via_arxiv["_source"] == "openalex_via_arxiv"
        assert via_arxiv["preprint_arxiv_id"] == "1706.03762"
        assert via_arxiv["followed_published"] is True

    def test_format_author_and_institution_profiles_guard_untyped_fields(self) -> None:
        author = formatting.format_author_profile(
            {
                "display_name": "Jane Doe",
                "id": "https://openalex.org/A1",
                "summary_stats": {"h_index": 12, "i10_index": 15},
                "last_known_institutions": [{"display_name": "MIT"}, {"display_name": ""}],
                "topics": [{"display_name": f"T{i}", "count": i} for i in range(7)],
                "affiliations": [
                    {
                        "institution": {"display_name": "MIT", "country_code": "US"},
                        "years": [2024, "bad", True, 2020],
                    }
                ],
            }
        )
        assert author["current_institutions"] == ["MIT"]
        assert len(author["top_topics"]) == 5
        assert author["affiliations"][0]["years"] == [2020, 2024]

        inst = formatting.format_institution_profile(
            {
                "id": "https://openalex.org/I1",
                "display_name": "MIT",
                "display_name_acronyms": ["MIT"],
                "display_name_alternatives": [f"Alt{i}" for i in range(12)],
                "lineage": ["https://openalex.org/I1", "https://openalex.org/I0"],
            }
        )
        assert len(inst["alternative_names"]) == 10
        assert inst["parent_institutions"] == ["https://openalex.org/I0"]


class TestFormatOpenalexAuthors:
    """Unit coverage for the extracted _format_openalex_authors slice helper."""

    def test_slices_page_and_dedupes_institutions(self) -> None:
        work = {
            "authorships": [
                {
                    "author": {"display_name": "Dan", "id": "A1"},
                    "author_position": "first",
                    "is_corresponding": True,
                    "institutions": [{"display_name": "MIT"}, {"display_name": "CSAIL"}],
                },
                {
                    "author": {"display_name": "Eve", "id": "A2"},
                    "author_position": "last",
                    "is_corresponding": False,
                    "institutions": [{"display_name": "MIT"}],
                },
                {
                    "author": {"display_name": "Frank", "id": "A3"},
                    "author_position": "middle",
                    "is_corresponding": False,
                    "institutions": [{"display_name": "Stanford"}],
                },
            ]
        }
        # author_count is the global total; the returned page is just [0, 2).
        out = formatting.format_openalex_authors(work, 0, 2)
        assert out["author_count"] == 3
        assert [a["name"] for a in out["authors"]] == ["Dan", "Eve"]
        assert out["authors"][0]["openalex_id"] == "A1"
        assert out["authors"][0]["position"] == "first"
        assert out["authors"][0]["is_corresponding"] is True
        # MIT appears on both page authors but is deduped in the roll-up.
        assert out["page_institutions"] == ["MIT", "CSAIL"]
        assert out["page_institution_count"] == 2

    def test_empty_authorships(self) -> None:
        out = formatting.format_openalex_authors({}, 0, 25)
        assert out["author_count"] == 0
        assert out["authors"] == []
        assert out["page_institutions"] == []
        assert out["page_institution_count"] == 0


class TestFormatMetadataBySource:
    """format_metadata_by_source routes a raw object to the right per-source
    formatter so get_paper_metadata and the batch path share one mapping."""

    def test_dispatches_each_source(self) -> None:
        arxiv_obj = {"id": "http://arxiv.org/abs/2301.00001v1", "title": "A"}
        assert (
            formatting.format_metadata_by_source("arxiv", arxiv_obj, "2301.00001")["_source"]
            == "arxiv"
        )
        bio_obj = {"doi": "10.1101/x", "title": "B"}
        assert (
            formatting.format_metadata_by_source("biorxiv", bio_obj, "10.1101/x")["_source"]
            == "biorxiv"
        )
        oa_obj = {"title": "C"}
        assert (
            formatting.format_metadata_by_source("openalex", oa_obj, "10.1/c")["_source"]
            == "openalex"
        )


class TestFlatMetadataFormatters:
    """`format_metadata_by_source` was asserted only on `_source`, so a
    mis-mapped field passed. The Crossref formatter has this coverage already.
    """

    def test_arxiv_field_mapping(self) -> None:
        out = formatting.format_arxiv_metadata(
            {
                "id": "http://arxiv.org/abs/2301.00001v2",
                "title": "A Paper",
                "published": "2023-01-01T00:00:00Z",
                "updated": "2023-02-01T00:00:00Z",
                "primary_category": "cs.LG",
                "categories": ["cs.LG", "stat.ML"],
                "links": [{"title": "pdf", "href": "http://arxiv.org/pdf/2301.00001v2"}],
                "doi": "10.1038/x",
                "journal_ref": "Nature 615 (2023) 1-9",
                "comment": "9 pages",
            },
            "2301.00001v2",
        )
        assert out == {
            "_source": "arxiv",
            "_canonical_id": "2301.00001v2",
            "arxiv_id": "2301.00001v2",
            "title": "A Paper",
            "published": "2023-01-01T00:00:00Z",
            "updated": "2023-02-01T00:00:00Z",
            "primary_category": "cs.LG",
            "categories": ["cs.LG", "stat.ML"],
            "pdf_url": "http://arxiv.org/pdf/2301.00001v2",
            "doi": "10.1038/x",
            "journal_ref": "Nature 615 (2023) 1-9",
            "comment": "9 pages",
        }

    def test_biorxiv_field_mapping_omits_followed_published_by_default(self) -> None:
        out = formatting.format_biorxiv_metadata(
            {
                "doi": "10.1101/2024.01.01.123",
                "title": "A Preprint",
                "date": "2024-01-01",
                "version": "2",
                "type": "new results",
                "category": "neuroscience",
                "license": "cc_by",
                "server": "bioRxiv",
                "published_doi": "10.1038/y",
                "published_journal": "Nature",
                "published_date": "2024-06-01",
                "pdf_url": "https://biorxiv.org/x.full.pdf",
            },
            "10.1101/2024.01.01.123",
        )
        assert out == {
            "_source": "biorxiv",
            "_canonical_id": "10.1101/2024.01.01.123",
            "doi": "10.1101/2024.01.01.123",
            "title": "A Preprint",
            "date": "2024-01-01",
            "version": "2",
            "type": "new results",
            "category": "neuroscience",
            "license": "cc_by",
            "server": "bioRxiv",
            "published_doi": "10.1038/y",
            "published_journal": "Nature",
            "published_date": "2024-06-01",
            "funding": [],
            "pdf_url": "https://biorxiv.org/x.full.pdf",
        }

    def test_openalex_metadata_surfaces_the_best_pdf_url(self) -> None:
        out = formatting.format_openalex_metadata(
            {
                "id": "W1",
                "title": "A Work",
                "doi": "https://doi.org/10.1234/x",
                "publication_year": 2023,
                "publication_date": "2023-05-01",
                "type": "article",
                "language": "en",
                "primary_location": {"source": {"display_name": "Nature"}},
                "open_access": {"is_oa": True, "oa_status": "gold", "oa_url": "https://oa/x"},
                "best_oa_location": {"pdf_url": "https://oa/x.pdf"},
            },
            "10.1234/x",
        )
        assert out["venue"] == "Nature"
        assert out["is_oa"] is True and out["oa_status"] == "gold"
        assert out["oa_url"] == "https://oa/x"
        # Documented on the openalex branch of get_paper_metadata's response.
        assert out["pdf_url"] == "https://oa/x.pdf"


class TestFormatCrossrefMetadata:
    """Field-mapping unit tests for the Crossref → unified-shape formatter."""

    def test_maps_list_fields_and_null_oa_fields(self) -> None:
        result = formatting.format_crossref_metadata(make_crossref_work(), "10.1162/tacl_a_99999")
        assert result["_source"] == "crossref"
        assert result["_canonical_id"] == "10.1162/tacl_a_99999"
        assert result["title"] == "A Brand New Paper Not Yet In OpenAlex"
        assert result["venue"] == "Transactions of the ACL"
        assert result["doi"] == "10.1162/tacl_a_99999"
        assert result["publication_year"] == 2026
        assert result["publication_date"] == "2026-05"
        assert result["language"] == "en"
        for null_field in ("pmid", "arxiv_id", "is_oa", "oa_status", "oa_url", "pdf_url"):
            assert result[null_field] is None

    @pytest.mark.parametrize(
        ("date_fields", "expected_year", "expected_date"),
        [
            pytest.param({"issued": {"date-parts": [[2025, 3, 7]]}}, 2025, "2025-03-07", id="full"),
            pytest.param({"issued": {"date-parts": [[2019]]}}, 2019, "2019", id="year_only"),
            pytest.param(
                {"published-online": {"date-parts": [[2022, 11]]}},
                2022,
                "2022-11",
                id="published_online_fallback",
            ),
            pytest.param({}, None, None, id="missing"),
            pytest.param(
                {"posted": {"date-parts": [[2025, 11, 3]]}}, 2025, "2025-11-03", id="posted_only"
            ),
            pytest.param(
                {
                    "issued": {"date-parts": [[2024, 6]]},
                    "posted": {"date-parts": [[2023, 1]]},
                },
                2024,
                "2024-06",
                id="issued_preferred_over_posted",
            ),
        ],
    )
    def test_date_extraction(
        self, date_fields: dict, expected_year: int | None, expected_date: str | None
    ) -> None:
        result = formatting.format_crossref_metadata({"title": ["X"], **date_fields}, "10.1/x")
        assert result["publication_year"] == expected_year
        assert result["publication_date"] == expected_date

    def test_empty_title_list_is_none(self) -> None:
        result = formatting.format_crossref_metadata({"title": [], "container-title": []}, "10.1/x")
        assert result["title"] is None
        assert result["venue"] is None


class TestCrossrefCitedByCount:
    """Crossref keeps the same number under its own name, `is-referenced-by-count`."""

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            pytest.param({"is-referenced-by-count": 868}, 868, id="valid_int"),
            pytest.param({}, None, id="absent"),
            *(
                pytest.param(
                    {"is-referenced-by-count": value},
                    None,
                    id=f"non_int_{type(value).__name__}_{value!r}",
                )
                for value in ("868", None, {}, [], 8.5, True, False)
            ),
        ],
    )
    def test_cited_by_count_extraction(self, extra: dict, expected: int | None) -> None:
        result = formatting.format_crossref_metadata({"title": ["X"], **extra}, "10.1/x")
        assert result["cited_by_count"] == expected


class TestFormatOpenalexWorkTriage:
    def test_extracts_full_triage_slice(self) -> None:
        from tests.helpers.provider_fakes import make_openalex_work

        work = make_openalex_work(
            id="https://openalex.org/W42",
            doi="https://doi.org/10.1038/Nature12373",
            ids={
                "pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334",
                "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313",
                "arxiv": "https://arxiv.org/abs/1706.03762v2",
            },
            title="Triage Paper",
            publication_year=2024,
            cited_by_count=99,
            open_access={"is_oa": True},
            authorships=[
                {"author": {"display_name": "Ada Lovelace"}},
                {"author": {"display_name": "Charles Babbage"}},
            ],
        )

        assert formatting.format_openalex_work_triage(work) == {
            "doi": "10.1038/Nature12373",
            "openalex_id": "https://openalex.org/W42",
            "pmid": "20079334",
            "pmcid": "PMC1762313",
            "arxiv_id": "1706.03762",
            "title": "Triage Paper",
            "first_author": "Ada Lovelace",
            "author_count": 2,
            "publication_year": 2024,
            "cited_by_count": 99,
            "is_oa": True,
        }

    def test_guards_missing_and_malformed_nested_fields(self) -> None:
        out = formatting.format_openalex_work_triage(
            {"doi": 123, "authorships": None, "open_access": "bad", "ids": "bad"}
        )

        assert out["doi"] is None
        assert out["first_author"] is None
        assert out["author_count"] == 0
        assert out["is_oa"] is None
        assert out["pmid"] is None
        assert out["pmcid"] is None
        assert out["arxiv_id"] is None

    @pytest.mark.parametrize("bad_authorships", [["not a dict"], [{"author": None}]])
    def test_malformed_authorship_entries_degrade_cleanly(self, bad_authorships) -> None:
        out = formatting.format_openalex_work_triage({"authorships": bad_authorships})
        assert out["first_author"] is None


class TestRawAffiliations:
    def test_openalex_and_crossref_authors_include_raw_affiliations(self):
        oa_work = {
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A1", "display_name": "Jane Doe"},
                    "author_position": "first",
                    "is_corresponding": True,
                    "institutions": [{"display_name": "Prometheus Biosciences"}],
                    "raw_affiliation_strings": ["Promontory Labs, San Francisco"],
                }
            ]
        }
        oa = formatting.format_openalex_authors(oa_work, 0, 10)
        assert oa["authors"][0]["institutions"] == ["Prometheus Biosciences"]
        assert oa["authors"][0]["raw_affiliations"] == ["Promontory Labs, San Francisco"]

        cr_work = {
            "author": [
                {
                    "given": "Jane",
                    "family": "Doe",
                    "sequence": "first",
                    "affiliation": [{"name": "Promontory Labs, San Francisco"}],
                }
            ]
        }
        cr = formatting.format_crossref_authors(cr_work, 0, 10)
        assert cr["authors"][0]["raw_affiliations"] == ["Promontory Labs, San Francisco"]
