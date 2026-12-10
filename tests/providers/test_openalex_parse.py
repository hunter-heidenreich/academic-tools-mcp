"""Unit tests for ``providers/openalex_parse.py``."""

import pytest

from academic_tools_mcp.providers import openalex, openalex_parse


def test_openalex_reexports_public_parse_helpers() -> None:
    for name in (
        "canonical_doi",
        "best_pdf_url",
        "canonical_institution_id",
        "canonical_author_id",
        "normalize_pmid",
        "is_pmid",
        "normalize_work_id",
        "is_work_id",
        "canonical_work_id",
        "reconstruct_abstract",
    ):
        assert getattr(openalex, name) is getattr(openalex_parse, name)


def test_parse_helpers_misc() -> None:
    assert openalex_parse.canonical_doi("https://doi.org/10.1038/Nature12373") == (
        "10.1038/nature12373"
    )
    assert openalex_parse._meta_count({"meta": {"count": 42}}) == 42
    assert openalex_parse._meta_count({"meta": {"count": -1}}) is None


class TestNormalizeAuthorId:
    @pytest.mark.parametrize(
        "spelling",
        [
            "A5023888391",
            "https://openalex.org/A5023888391",
            "http://openalex.org/A5023888391",
            "openalex.org/A5023888391",
            "https://www.openalex.org/A5023888391",
            "https://api.openalex.org/authors/A5023888391",
            "HTTPS://OpenAlex.ORG/A5023888391",
            "https://openalex.org/A5023888391/",
            "  https://openalex.org/A5023888391  ",
        ],
    )
    def test_url_family_collapses_to_the_bare_id(self, spelling: str) -> None:
        assert openalex_parse._normalize_author_id(spelling) == "A5023888391"

    @pytest.mark.parametrize(
        "spelling",
        [
            "https://orcid.org/0000-0001-6187-6610",
            "http://orcid.org/0000-0001-6187-6610",
            "https://www.orcid.org/0000-0001-6187-6610",
            "orcid.org/0000-0001-6187-6610",
            "orcid:0000-0001-6187-6610",
            "ORCID:0000-0001-6187-6610",
            "  0000-0001-6187-6610  ",
        ],
    )
    def test_every_orcid_spelling_folds_to_the_bare_form(self, spelling: str) -> None:
        assert openalex_parse._normalize_author_id(spelling) == "0000-0001-6187-6610"

    def test_unrecognised_string_is_returned_stripped(self) -> None:
        assert openalex_parse._normalize_author_id("  not-an-id  ") == "not-an-id"


class TestCanonicalAuthorId:
    def test_every_url_spelling_shares_one_key(self) -> None:
        keys = {
            openalex_parse.canonical_author_id(s)
            for s in (
                "A5023888391",
                "a5023888391",
                "https://openalex.org/A5023888391",
                "http://openalex.org/A5023888391/",
                "https://api.openalex.org/authors/A5023888391",
            )
        }
        assert keys == {"a5023888391"}

    def test_every_orcid_spelling_is_one_key(self) -> None:
        keys = {
            openalex_parse.canonical_author_id(s)
            for s in (
                "https://orcid.org/0000-0001-6187-6610",
                "http://orcid.org/0000-0001-6187-6610",
                "orcid:0000-0001-6187-6610",
                "0000-0001-6187-6610",
            )
        }
        assert keys == {"0000-0001-6187-6610"}

    def test_the_check_character_is_folded(self) -> None:
        """OpenAlex resolves either case, so folding cannot cost a lookup."""
        assert openalex_parse.canonical_author_id(
            "0000-0003-3293-488X"
        ) == openalex_parse.canonical_author_id("0000-0003-3293-488x")


class TestCanonicalFromResponseDoi:
    """The response-side counterpart of ``canonical_doi``; a disagreement
    between the two is what makes a batch report a returned work as missing."""

    @pytest.mark.parametrize(
        "prefix",
        [
            "https://doi.org/",
            "http://doi.org/",
            "https://dx.doi.org/",
            "http://dx.doi.org/",
            "https://www.doi.org/",
            "HTTPS://DOI.ORG/",
        ],
    )
    def test_strips_every_resolver_prefix(self, prefix: str) -> None:
        assert openalex_parse._canonical_from_response_doi(f"{prefix}10.1234/Foo") == "10.1234/foo"

    def test_bare_doi_and_unusual_tails(self) -> None:
        assert openalex_parse._canonical_from_response_doi("10.1234/FOO") == "10.1234/foo"
        assert (
            openalex_parse._canonical_from_response_doi("https://doi.org/weird/thing")
            == "weird/thing"
        )
        assert openalex_parse._canonical_from_response_doi("  https://doi.org/10.1/a  ") == "10.1/a"

    @pytest.mark.parametrize("bad", [None, "", "   ", 42, 3.5, [], {}, {"doi": "x"}, True])
    def test_anything_unusable_is_none_not_a_crash(self, bad: object) -> None:
        assert openalex_parse._canonical_from_response_doi(bad) is None


class TestReconstructAbstract:
    @pytest.mark.parametrize(
        ("index", "expected"),
        [
            ({"Hello": [0], "world": [1]}, "Hello world"),
            ({"world": [1], "Hello": [0], "beautiful": [2]}, "Hello world beautiful"),
            ({"the": [0, 2], "cat": [1], "sat": [3]}, "the cat the sat"),
            ({}, ""),
            (None, ""),
            # Mixed position types must not raise TypeError in sort.
            ({"a": [0], "b": ["1"], "c": [2]}, "a c"),
            # bool subclasses int; negative indices sort before 0.
            (
                {
                    "Hello": [0],
                    "bogus_true": [True],
                    "bogus_false": [False],
                    "bogus_neg": [-1],
                    "world": [1],
                },
                "Hello world",
            ),
        ],
        ids=[
            "simple",
            "out_of_order",
            "repeated_words",
            "empty",
            "none",
            "mixed_position_types",
            "bool_and_negative_ignored",
        ],
    )
    def test_valid_and_partially_dirty_indices(self, index: object, expected: str) -> None:
        assert openalex_parse.reconstruct_abstract(index) == expected

    @pytest.mark.parametrize(
        "malformed",
        [
            ["Hello", "world"],  # a list body -> AttributeError on .items()
            "Hello world",  # a plain string
            42,
            {"word": 5},  # non-list positions -> TypeError in `for`
            {"word": "0"},
            {5: [0]},  # non-str word
        ],
    )
    def test_a_malformed_index_is_empty_not_a_crash(self, malformed: object) -> None:
        assert openalex_parse.reconstruct_abstract(malformed) == ""


class TestNormalizePmid:
    """Every spelling of one PMID must reach one key, as with arXiv IDs — and
    ``is_pmid``'s two tiers are what keep a freeform ``import_paper`` label out."""

    @pytest.mark.parametrize(
        "spelling",
        [
            "20079334",
            "  20079334  ",
            "pmid:20079334",
            "PMID:20079334",
            "pmid: 20079334",
            "pmid:pmid:20079334",
            "https://pubmed.ncbi.nlm.nih.gov/20079334",
            "https://pubmed.ncbi.nlm.nih.gov/20079334/",
            "http://www.pubmed.ncbi.nlm.nih.gov/20079334/",
            "pubmed.ncbi.nlm.nih.gov/20079334",
            "HTTPS://PUBMED.NCBI.NLM.NIH.GOV/20079334/",
            "https://pubmed.ncbi.nlm.nih.gov/20079334/?foo=1",
            "https://www.ncbi.nlm.nih.gov/pubmed/20079334",
            "pmid:https://pubmed.ncbi.nlm.nih.gov/20079334",
        ],
    )
    def test_every_spelling_normalizes_to_bare_digits(self, spelling: str) -> None:
        assert openalex_parse.normalize_pmid(spelling) == "20079334"
        assert openalex_parse.is_pmid(spelling) is True

    def test_normalize_is_idempotent(self) -> None:
        for spelling in ("pmid:20079334", "https://pubmed.ncbi.nlm.nih.gov/20079334/", "nonsense"):
            once = openalex_parse.normalize_pmid(spelling)
            assert openalex_parse.normalize_pmid(once) == once

    @pytest.mark.parametrize(
        "identifier",
        [
            "2301.00001",
            "2301.00001v2",
            "hep-th/9901001",
            "10.1234/x",
            "10.1101/2020.01.01.000001",
            "W2741809807",
            "my-thesis",
            "",
            "1234",
            "123456",
            "123456789",
        ],
    )
    def test_non_pmids_are_not_claimed(self, identifier: str) -> None:
        assert openalex_parse.is_pmid(identifier) is False

    def test_explicit_prefix_claims_a_short_pmid(self) -> None:
        """The tier split: bare "1" is a label, ``pmid:1`` is unambiguous."""
        assert openalex_parse.is_pmid("1") is False
        assert openalex_parse.is_pmid("pmid:1") is True
        assert openalex_parse.normalize_pmid("pmid:1") == "1"


class TestNormalizeInstitutionId:
    @pytest.mark.parametrize(
        "raw",
        [
            "I27837315",
            "  I27837315  ",
            "https://openalex.org/I27837315",
            "https://openalex.org/institutions/I27837315",
            "http://api.openalex.org/institutions/I27837315",
        ],
    )
    def test_openalex_spellings_fold_to_the_bare_id(self, raw: str) -> None:
        assert openalex_parse.canonical_institution_id(raw) == "i27837315"

    @pytest.mark.parametrize(
        "raw",
        [
            "00jmfr291",
            "ror:00jmfr291",
            "ROR:00jmfr291",
            "https://ror.org/00jmfr291",
            "ror.org/00jmfr291",
            "https://ror.org/00jmfr291/",
            "ror:https://ror.org/00jmfr291/",
            "ror:ror:00jmfr291",
        ],
    )
    def test_ror_spellings_fold_to_the_bare_ror(self, raw: str) -> None:
        assert openalex_parse.canonical_institution_id(raw) == "00jmfr291"

    def test_normalization_is_idempotent(self) -> None:
        once = openalex_parse._normalize_institution_id("https://ror.org/00jmfr291")
        assert openalex_parse._normalize_institution_id(once) == once

    def test_a_bare_ror_takes_the_scheme_prefix_in_the_path(self) -> None:
        assert openalex_parse._institution_path_id("00jmfr291") == "ror:00jmfr291"
        assert openalex_parse._institution_path_id("I27837315") == "I27837315"

    def test_an_openalex_id_is_not_mistaken_for_a_ror(self) -> None:
        assert not openalex_parse._looks_like_ror("I27837315")


class TestNormalizeWorkId:
    @pytest.mark.parametrize(
        "spelling",
        [
            "W4312223440",
            "  W4312223440  ",
            "w4312223440",
            "openalex:W4312223440",
            "OPENALEX:W4312223440",
            "openalex: W4312223440",
            "openalex:openalex:W4312223440",
            "https://openalex.org/W4312223440",
            "https://openalex.org/W4312223440/",
            "http://www.openalex.org/W4312223440",
            "https://api.openalex.org/works/W4312223440",
            "openalex.org/W4312223440",
            "HTTPS://OPENALEX.ORG/W4312223440",
            "openalex:https://openalex.org/W4312223440",
        ],
    )
    def test_every_spelling_claims_and_folds_to_one_key(self, spelling: str) -> None:
        assert openalex_parse.is_work_id(spelling) is True
        assert openalex_parse.canonical_work_id(spelling) == "w4312223440"

    def test_normalize_keeps_case_and_is_idempotent(self) -> None:
        assert openalex_parse.normalize_work_id("openalex:W4312223440") == "W4312223440"
        for spelling in ("openalex:W1", "https://openalex.org/W4312223440/", "nonsense"):
            once = openalex_parse.normalize_work_id(spelling)
            assert openalex_parse.normalize_work_id(once) == once

    @pytest.mark.parametrize(
        "identifier",
        [
            "2301.00001",
            "hep-th/9901001",
            "10.1234/x",
            "10.1101/2020.01.01.000001",
            "20079334",
            "pmid:20079334",
            "A5023888391",
            "I27837315",
            "https://openalex.org/A5023888391",
            "my-thesis",
            "",
            "W",
            "Wabc",
            "W1",
            "W123",
            "W2024",
            "W1234567",
        ],
    )
    def test_non_work_ids_are_not_claimed(self, identifier: str) -> None:
        assert openalex_parse.is_work_id(identifier) is False

    def test_explicit_prefix_and_bare_length_bounds(self) -> None:
        assert openalex_parse.is_work_id("W1") is False
        assert openalex_parse.is_work_id("openalex:W1") is True
        assert openalex_parse.is_work_id("https://openalex.org/W1") is True
        assert openalex_parse.is_work_id("W1234567") is False
        assert openalex_parse.is_work_id("W12345678") is True

    @pytest.mark.parametrize("digits", [8, 9, 10])
    def test_every_live_length_is_claimed_bare(self, digits: int) -> None:
        assert openalex_parse.is_work_id("W" + "1" * digits) is True


class TestNormalizePmcid:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("PMC1234567", "PMC1234567"),
            ("pmc1234567", "PMC1234567"),
            ("pmc:1234567", "PMC1234567"),
            ("pmcid:PMC1234567", "PMC1234567"),
            ("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1234567/", "PMC1234567"),
            ("https://pmc.ncbi.nlm.nih.gov/articles/PMC1234567", "PMC1234567"),
            ("https://europepmc.org/article/PMC/PMC1234567", "PMC1234567"),
        ],
    )
    def test_is_and_normalize_pmcid(self, raw: str, expected: str) -> None:
        assert openalex_parse.is_pmcid(raw) is True
        assert openalex_parse.normalize_pmcid(raw) == expected
        assert openalex_parse.canonical_pmcid(raw) == expected.lower()

    @pytest.mark.parametrize(
        "raw", ["1234567", "pmid:1234567", "W4312223440", "10.1234/x", "my-pmc"]
    )
    def test_non_pmcids_not_claimed(self, raw: str) -> None:
        assert openalex_parse.is_pmcid(raw) is False


class TestWorkPmidAndPmcid:
    @pytest.mark.parametrize(
        ("work", "expected"),
        [
            ({"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/20079334"}}, "20079334"),
            ({"ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/42"}}, "42"),
            ({"ids": {"pmid": ""}}, None),
            ({"ids": {"pmid": "not-digits"}}, None),
            ({"ids": {"pmid": 12345}}, None),
            ({"ids": None}, None),
            ({}, None),
        ],
    )
    def test_work_pmid(self, work: dict[str, object], expected: str | None) -> None:
        assert openalex_parse.work_pmid(work) == expected

    @pytest.mark.parametrize(
        ("work", "expected"),
        [
            (
                {"ids": {"pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC1762313"}},
                "PMC1762313",
            ),
            ({"ids": {"pmcid": "pmc1762313"}}, "PMC1762313"),
            ({"ids": {"pmcid": ""}}, None),
            ({"ids": {"pmcid": "1762313"}}, None),
            ({"ids": {"pmcid": 12345}}, None),
            ({"ids": None}, None),
            ({}, None),
        ],
    )
    def test_work_pmcid(self, work: dict[str, object], expected: str | None) -> None:
        assert openalex_parse.work_pmcid(work) == expected
