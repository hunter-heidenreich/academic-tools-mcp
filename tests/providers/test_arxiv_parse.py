"""Unit tests for ``providers/arxiv_parse.py``."""

import xml.etree.ElementTree as ET

import pytest
from defusedxml.ElementTree import fromstring

from academic_tools_mcp.providers import arxiv, arxiv_parse


def test_arxiv_reexports_public_parse_helpers() -> None:
    for name in (
        "ARXIV_DOI_PREFIX",
        "OLD_ARCHIVE_PATTERN",
        "OLD_NUMBER_PATTERN",
        "normalize_arxiv_id",
        "canonical_arxiv_id",
        "is_arxiv_id",
        "strip_version",
        "base_arxiv_id",
        "id_from_entry",
    ):
        assert getattr(arxiv, name) is getattr(arxiv_parse, name)


def test_arxiv_parse_misc_helpers() -> None:
    assert arxiv_parse.strip_version("math.GT/0309136v2") == "math.GT/0309136"
    assert arxiv_parse._version_number("2301.00001v3") == 3
    assert arxiv_parse._version_number("2301.00001") == 0
    assert arxiv_parse.id_from_entry({"id": "http://arxiv.org/abs/2301.00001v1"}) == "2301.00001v1"
    assert arxiv_parse.id_from_entry({"id": 123}) == ""

    feed = fromstring(
        '<feed xmlns="http://www.w3.org/2005/Atom"'
        ' xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"'
        ' xmlns:arxiv="http://arxiv.org/schemas/atom">'
        "<opensearch:totalResults>42</opensearch:totalResults>"
        "<entry>"
        "<id>http://arxiv.org/abs/2301.00001v1</id>"
        "<title>Test\n  Paper</title>"
        "<summary>Test\n  Abstract</summary>"
        "<published>2023-01-01T00:00:00Z</published>"
        "<updated>2023-01-02T00:00:00Z</updated>"
        "<author><name>Ada Lovelace</name>"
        "<arxiv:affiliation>MIT</arxiv:affiliation></author>"
        '<arxiv:primary_category term="cs.AI"/>'
        '<category term="cs.AI"/>'
        "</entry>"
        "</feed>"
    )
    assert arxiv_parse._total_results(feed) == 42
    entry = feed.find(f"{{{arxiv_parse._ATOM_NS}}}entry")
    assert entry is not None
    assert arxiv_parse._is_error_entry(entry) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Wed, 02 Aug 2023 00:41:18 GMT", "2023-08-02T00:41:18Z"),
        ("Mon, 12 Jun 2017 17:57:34 GMT", "2017-06-12T17:57:34Z"),
        ("not a date", None),
        ("", None),
        (None, None),
    ],
)
def test_iso_utc_dates_convert_or_degrade_to_none(raw: str | None, expected: str | None) -> None:
    assert arxiv_parse._iso_utc(raw) == expected


# ---------------------------------------------------------------------------
# ID normalization
# ---------------------------------------------------------------------------


class TestNormalizeArxivId:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2301.00001", "2301.00001"),
            ("2301.00001v2", "2301.00001v2"),
            ("hep-th/9901001", "hep-th/9901001"),
            ("hep-th/9901001v1", "hep-th/9901001v1"),
            ("https://arxiv.org/abs/2301.00001", "2301.00001"),
            ("https://arxiv.org/abs/2301.00001v2", "2301.00001v2"),
            ("https://arxiv.org/pdf/2301.00001.pdf", "2301.00001"),
            ("https://arxiv.org/pdf/2301.00001v2", "2301.00001v2"),
            ("https://arxiv.org/abs/hep-th/9901001", "hep-th/9901001"),
            ("https://arxiv.org/html/2301.00001v2", "2301.00001v2"),
            ("https://arxiv.org/html/hep-th/9901001", "hep-th/9901001"),
            ("https://arxiv.org/html/2301.00001#S3", "2301.00001"),
            ("  2301.00001  ", "2301.00001"),
            ("http://arxiv.org/abs/2301.00001", "2301.00001"),
            ("https://arxiv.org/abs/2301.00001?context=cs", "2301.00001"),
            ("https://arxiv.org/abs/2301.00001#abstract", "2301.00001"),
            ("https://arxiv.org/pdf/2301.00001v2.pdf?download=1", "2301.00001v2"),
            ("https://arxiv.org/abs/math.GT/0309136v2", "math.GT/0309136v2"),
        ],
    )
    def test_spellings(self, raw: str, expected: str) -> None:
        assert arxiv_parse.normalize_arxiv_id(raw) == expected


class TestCanonicalArxivId:
    """The version is part of a paper's identity, so it is part of the key."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2301.00001v2", "2301.00001v2"),
            ("2301.00001", "2301.00001"),
            ("hep-TH/9901001", "hep-th/9901001"),
            ("https://arxiv.org/abs/2301.00001v3", "2301.00001v3"),
            ("hep-th/9901001v1", "hep-th/9901001v1"),
            ("math.GT/0309136v2", "math.gt/0309136v2"),
        ],
    )
    def test_spellings(self, raw: str, expected: str) -> None:
        assert arxiv_parse.canonical_arxiv_id(raw) == expected

    def test_versions_do_not_collide(self) -> None:
        v1 = arxiv_parse.canonical_arxiv_id("2301.00001v1")
        v2 = arxiv_parse.canonical_arxiv_id("2301.00001v2")
        bare = arxiv_parse.canonical_arxiv_id("2301.00001")
        assert len({v1, v2, bare}) == 3


class TestBaseArxivId:
    """``base_arxiv_id`` is the version-stripped "latest" form."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2301.00001v2", "2301.00001"),
            ("2301.00001", "2301.00001"),
            ("hep-th/9901001v1", "hep-th/9901001"),
            ("math.GT/0309136v2", "math.gt/0309136"),
        ],
    )
    def test_spellings(self, raw: str, expected: str) -> None:
        assert arxiv_parse.base_arxiv_id(raw) == expected

    def test_all_versions_share_one_base(self) -> None:
        assert (
            arxiv_parse.base_arxiv_id("2301.00001v1")
            == arxiv_parse.base_arxiv_id("2301.00001v9")
            == arxiv_parse.base_arxiv_id("2301.00001")
        )


class TestArxivPrefixNormalization:
    """``arXiv:2301.00001`` is the form arXiv's own "Cite as" box prints.

    Left unstripped it was neither an arXiv shape (so the router sent the
    paper to the ``manual`` namespace) nor a valid ``id_list`` value, and the
    canonical key carried the prefix — a second cache entry for one paper.
    """

    @pytest.mark.parametrize(
        ("spelling", "expected"),
        [
            ("arXiv:2301.00001", "2301.00001"),
            ("arxiv:2301.00001", "2301.00001"),
            ("ARXIV:2301.00001", "2301.00001"),
            ("arXiv: 2301.00001", "2301.00001"),
            ("  arXiv:2301.00001v2  ", "2301.00001v2"),
            ("arXiv:hep-th/9901001", "hep-th/9901001"),
            # Prefix stripped before the URL handling, as `doinorm.normalize`
            # does for `doi:` — both nested forms occur in the wild.
            ("arXiv:https://arxiv.org/abs/2301.00001", "2301.00001"),
            ("arXiv:arXiv:2301.00001", "2301.00001"),
        ],
    )
    def test_the_prefix_is_stripped(self, spelling: str, expected: str) -> None:
        assert arxiv_parse.normalize_arxiv_id(spelling) == expected
        assert arxiv_parse.canonical_arxiv_id(spelling) == expected.lower()

    def test_normalization_is_idempotent(self) -> None:
        for spelling in ("arXiv:2301.00001", "arXiv:arXiv:2301.00001", "2301.00001", "notes"):
            once = arxiv_parse.normalize_arxiv_id(spelling)
            assert arxiv_parse.normalize_arxiv_id(once) == once

    def test_a_string_that_merely_contains_arxiv_is_untouched(self) -> None:
        assert arxiv_parse.normalize_arxiv_id("my-arxiv:notes") == "my-arxiv:notes"
        assert arxiv_parse.normalize_arxiv_id("arxivorama") == "arxivorama"


class TestSpellingsThatMissedTheRouter:
    """Regression: each of these normalized to itself, so `is_arxiv_id` said no.

    A rejected spelling does not merely fail to fetch — it is not an arXiv
    *shape*, so `routing.resolve_target` files the paper under `manual` and the
    same paper caches, downloads and converts a second time.
    """

    @pytest.mark.parametrize(
        "spelling",
        [
            "https://www.arxiv.org/abs/2301.00001",
            "http://export.arxiv.org/abs/2301.00001",
            "arxiv.org/abs/2301.00001",
            "HTTPS://ARXIV.ORG/abs/2301.00001",
            "https://arxiv.org/abs/2301.00001/",
            "https://ARXIV.org/pdf/2301.00001.PDF",
            "10.48550/arXiv.2301.00001",
            "10.48550/arxiv.2301.00001",
            "https://doi.org/10.48550/arXiv.2301.00001",
            "doi:10.48550/arXiv.2301.00001",
            "arXiv:10.48550/arXiv.2301.00001",
        ],
    )
    def test_it_normalizes_to_the_bare_id(self, spelling: str) -> None:
        from academic_tools_mcp import routing

        assert arxiv_parse.canonical_arxiv_id(spelling) == "2301.00001"
        assert arxiv_parse.is_arxiv_id(spelling)
        assert routing.resolve_target(spelling)["namespace"] == arxiv.NAMESPACE

    def test_an_old_style_id_survives_the_doi_form(self) -> None:
        assert arxiv_parse.normalize_arxiv_id("10.48550/arXiv.hep-th/9901001") == "hep-th/9901001"
        assert arxiv_parse.canonical_arxiv_id("10.48550/arXiv.math.GT/0309136") == "math.gt/0309136"

    @pytest.mark.parametrize(
        "identifier",
        [
            "10.48550/arXiv.not-a-paper",
            "10.48550/dryad.abc123",
            "10.1101/2020.01.01.123456",
            "https://example.com/abs/2301.00001",
            "notarxiv.org/abs/2301.00001",
            "my-arxiv:notes",
        ],
    )
    def test_a_look_alike_is_left_alone(self, identifier: str) -> None:
        assert not arxiv_parse.is_arxiv_id(identifier)
        assert arxiv_parse.normalize_arxiv_id(identifier) == identifier

    def test_the_doi_prefix_is_exported_for_bibtex(self) -> None:
        """One spelling of the prefix, as `acl.ACL_DOI_PREFIX` is."""
        from academic_tools_mcp import bibtex

        assert arxiv_parse.ARXIV_DOI_PREFIX == "10.48550/arXiv."
        assert bibtex._arxiv_eprint_from_doi("10.48550/arXiv.1706.03762v2") == "1706.03762"
        # Case survives: BibTeX's eprint field keeps the archive class.
        assert bibtex._arxiv_eprint_from_doi("10.48550/arXiv.math.GT/0309136") == "math.GT/0309136"
        assert bibtex._arxiv_eprint_from_doi("10.1234/other") == ""


# ---------------------------------------------------------------------------
# XML parsing
# ---------------------------------------------------------------------------

_SAMPLE_ENTRY_XML = """\
<entry xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <id>http://arxiv.org/abs/1706.03762v7</id>
  <updated>2023-08-02T00:52:10Z</updated>
  <published>2017-06-12T17:57:34Z</published>
  <title>Attention Is All
    You Need</title>
  <summary>The dominant sequence transduction models are based on complex
    recurrent or convolutional neural networks.</summary>
  <author>
    <name>Ashish Vaswani</name>
    <arxiv:affiliation>Google Brain</arxiv:affiliation>
  </author>
  <author>
    <name>Noam Shazeer</name>
  </author>
  <arxiv:comment>15 pages, 5 figures</arxiv:comment>
  <arxiv:journal_ref>Advances in Neural Information Processing Systems 30 (2017)</arxiv:journal_ref>
  <arxiv:doi>10.48550/arXiv.1706.03762</arxiv:doi>
  <link href="http://arxiv.org/abs/1706.03762v7" rel="alternate" type="text/html"/>
  <link href="http://arxiv.org/pdf/1706.03762v7" rel="related" type="application/pdf" title="pdf"/>
  <arxiv:primary_category term="cs.CL" scheme="http://arxiv.org/schemas/atom"/>
  <category term="cs.CL" scheme="http://arxiv.org/schemas/atom"/>
  <category term="cs.LG" scheme="http://arxiv.org/schemas/atom"/>
</entry>
"""

_MINIMAL_ENTRY_XML = """\
<entry xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <id>http://arxiv.org/abs/2301.00001v1</id>
  <updated>2023-01-01T00:00:00Z</updated>
  <published>2023-01-01T00:00:00Z</published>
  <title>A Simple Paper</title>
  <summary>A short abstract.</summary>
  <author>
    <name>Jane Doe</name>
  </author>
  <link href="http://arxiv.org/abs/2301.00001v1" rel="alternate" type="text/html"/>
  <arxiv:primary_category term="cs.AI" scheme="http://arxiv.org/schemas/atom"/>
  <category term="cs.AI" scheme="http://arxiv.org/schemas/atom"/>
</entry>
"""


class TestParseEntry:
    def _parse(self, xml_str: str) -> dict:
        return arxiv_parse._parse_entry(ET.fromstring(xml_str))

    def test_parses_full_entry(self) -> None:
        result = self._parse(_SAMPLE_ENTRY_XML)
        assert result["id"] == "http://arxiv.org/abs/1706.03762v7"
        assert result["title"] == "Attention Is All You Need"
        assert "complex\n" not in result["summary"]
        assert "complex recurrent" in result["summary"]
        assert result["published"] == "2017-06-12T17:57:34Z"
        assert result["updated"] == "2023-08-02T00:52:10Z"
        assert result["authors"] == [
            {"name": "Ashish Vaswani", "affiliations": ["Google Brain"]},
            {"name": "Noam Shazeer", "affiliations": []},
        ]
        assert result["categories"] == ["cs.CL", "cs.LG"]
        assert result["primary_category"] == "cs.CL"
        assert len(result["links"]) == 2
        pdf_links = [link for link in result["links"] if link.get("title") == "pdf"]
        assert len(pdf_links) == 1
        assert "1706.03762v7" in pdf_links[0]["href"]
        assert result["comment"] == "15 pages, 5 figures"
        assert "Neural Information Processing" in result["journal_ref"]
        assert result["doi"] == "10.48550/arXiv.1706.03762"

    def test_parses_minimal_entry(self) -> None:
        result = self._parse(_MINIMAL_ENTRY_XML)
        assert result["comment"] is None
        assert result["journal_ref"] is None
        assert result["doi"] is None
        assert result["authors"] == [{"name": "Jane Doe", "affiliations": []}]


class TestParseEntryDegenerate:
    @staticmethod
    def _parse(inner: str) -> dict:
        xml = (
            '<entry xmlns="http://www.w3.org/2005/Atom"'
            ' xmlns:arxiv="http://arxiv.org/schemas/atom">'
            f"{inner}</entry>"
        )
        return arxiv_parse._parse_entry(ET.fromstring(xml))

    def test_an_author_without_a_name_becomes_an_empty_string(self) -> None:
        parsed = self._parse("<author><arxiv:affiliation>MIT</arxiv:affiliation></author>")
        assert parsed["authors"] == [{"name": "", "affiliations": ["MIT"]}]

    def test_an_empty_affiliation_is_dropped(self) -> None:
        parsed = self._parse("<author><name>Jane Doe</name><arxiv:affiliation/></author>")
        assert parsed["authors"] == [{"name": "Jane Doe", "affiliations": []}]

    def test_a_link_without_href_or_rel_keeps_the_shape(self) -> None:
        parsed = self._parse('<link title="pdf"/>')
        assert parsed["links"] == [{"href": "", "rel": "", "title": "pdf"}]

    def test_a_category_without_a_term_is_dropped(self) -> None:
        parsed = self._parse('<category scheme="x"/><category term="cs.AI"/>')
        assert parsed["categories"] == ["cs.AI"]

    def test_a_missing_id_and_primary_category_are_empty_strings(self) -> None:
        parsed = self._parse("<title>T</title>")
        assert parsed["id"] == ""
        assert parsed["primary_category"] == ""

    def test_an_empty_entry_parses_to_the_full_shape(self) -> None:
        """Every key is present whatever the feed omits — the tool layer slices it."""
        parsed = self._parse("")
        assert parsed == {
            "id": "",
            "title": "",
            "summary": "",
            "published": "",
            "updated": "",
            "authors": [],
            "categories": [],
            "primary_category": "",
            "links": [],
            "comment": None,
            "journal_ref": None,
            "doi": None,
        }
