import re

import pytest

from academic_tools_mcp import bibtex
from academic_tools_mcp.bibtex import (
    _extract_last_name,
    _format_authors_bibtex,
    _generate_key,
    generate_acl_bibtex,
    generate_arxiv_bibtex,
    generate_bibtex,
    generate_biorxiv_bibtex,
)


def _work(**overrides):
    base = {
        "type": "article",
        "title": "Test Paper",
        "publication_year": 2022,
        "doi": "https://doi.org/10.1234/test",
        "authorships": [{"author": {"display_name": "John Smith"}, "institutions": []}],
        "biblio": {
            "volume": "1",
            "issue": "2",
            "first_page": "10",
            "last_page": "20",
        },
        "primary_location": {
            "source": {
                "display_name": "Test Journal",
                "host_organization_name": "Test Publisher",
            }
        },
        "ids": {},
    }
    base.update(overrides)
    return base


def _arxiv_paper(**overrides):
    base = {
        "id": "http://arxiv.org/abs/1706.03762v7",
        "title": "Attention Is All You Need",
        "summary": "The dominant sequence transduction models...",
        "published": "2017-06-12T17:57:34Z",
        "updated": "2023-08-02T00:52:10Z",
        "authors": [
            {"name": "Ashish Vaswani", "affiliations": ["Google Brain"]},
            {"name": "Noam Shazeer", "affiliations": []},
        ],
        "categories": ["cs.CL", "cs.LG"],
        "primary_category": "cs.CL",
        "links": [
            {"href": "http://arxiv.org/abs/1706.03762v7", "rel": "alternate", "title": None},
            {"href": "http://arxiv.org/pdf/1706.03762v7", "rel": "related", "title": "pdf"},
        ],
        "comment": "15 pages, 5 figures",
        "journal_ref": None,
        "doi": None,
    }
    base.update(overrides)
    return base


def _biorxiv_paper(**overrides):
    base = {
        "doi": "10.1101/2024.01.01.573838",
        "title": "A Great Discovery in Cell Biology",
        "authors": [
            {"name": "S. Fujii"},
            {"name": "Y. Wang"},
        ],
        "date": "2024-01-02",
        "version": "2",
        "server": "biorxiv",
        "published_doi": None,
        "category": "cell biology",
    }
    base.update(overrides)
    return base


class TestExtractLastName:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("John Smith", "smith"),
            ("Derek van Tilborg", "vantilborg"),
            ("Maria de la Cruz", "delacruz"),
            ("Madonna", "madonna"),
            ("François Müller", "muller"),
            ("Andrew J. Ballard", "ballard"),
            # Non-decomposable characters under NFKD must be transliterated.
            ("Lars Løkke", "lokke"),
            ("Lech Wałęsa", "walesa"),
            ("Hans Straße", "strasse"),
            # Punctuation illegal in a BibTeX key is stripped.
            ("Conor O'Brien", "obrien"),
            ("Irene Joliot-Curie", "joliotcurie"),
        ],
    )
    def test_extract_last_name(self, name, expected):
        key = _extract_last_name(name)
        assert key == expected
        assert key.isascii()
        assert re.fullmatch(r"[a-z0-9]+", key)


class TestFormatAuthorsBibtex:
    @pytest.mark.parametrize(
        ("names", "expected"),
        [
            (["John Smith"], "Smith, John"),
            (["John Smith", "Jane Doe"], "Smith, John and Doe, Jane"),
            (["Derek van Tilborg"], "van Tilborg, Derek"),
            (["John Smith", ""], "Smith, John"),
            (["Ludwig van den Berg"], "van den Berg, Ludwig"),
        ],
    )
    def test_format_authors(self, names, expected):
        authorships = [{"author": {"display_name": n}} for n in names]
        assert _format_authors_bibtex(authorships) == expected


class TestGenerateKey:
    @pytest.mark.parametrize(
        ("authors", "year", "title", "expected"),
        [
            (["John Smith"], 2022, "A Novel Approach to Testing", "smith2022novel"),
            (["Derek van Tilborg"], 2022, "Exposing the Limitations", "vantilborg2022exposing"),
            # "Some" is a quantifier, so the key lands on the noun.
            ([], 2022, "Some Paper", "unknown2022paper"),
            (["Jane Doe"], 2021, "The Art of Programming", "doe2021art"),
            (["Augustin Žídek"], 2021, "Protein Folding", "zidek2021protein"),
        ],
    )
    def test_generate_key(self, authors, year, title, expected):
        work = {
            "authorships": [{"author": {"display_name": n}} for n in authors],
            "publication_year": year,
            "title": title,
        }
        key = _generate_key(work)
        assert key == expected
        assert key.isascii()


class TestGenerateBibtex:
    def test_article(self):
        bib = generate_bibtex(_work())
        assert bib.startswith("@article{smith2022test,")
        assert "journal={Test Journal}" in bib
        assert "volume={1}" in bib
        assert "number={2}" in bib
        assert "pages={10--20}" in bib
        assert "year={2022}" in bib
        assert "doi={10.1234/test}" in bib

    @pytest.mark.parametrize(
        ("work_type", "prefix", "present", "absent"),
        [
            ("preprint", "@misc{", (), ("journal=",)),
            ("conference-paper", "@inproceedings{", ("booktitle={Test Journal}",), ("journal=",)),
            ("book-chapter", "@incollection{", ("booktitle={Test Journal}",), ()),
            ("report", "@techreport{", ("institution={Test Journal}",), ("journal=",)),
            ("something-new", "@misc{", (), ()),
        ],
    )
    def test_entry_type_and_venue_field(self, work_type, prefix, present, absent):
        bib = generate_bibtex(_work(type=work_type))
        assert bib.startswith(prefix)
        for snippet in present:
            assert snippet in bib
        for snippet in absent:
            assert snippet not in bib

    def test_dissertation(self):
        work = _work(
            type="dissertation",
            authorships=[
                {
                    "author": {"display_name": "Jane Doe"},
                    "institutions": [{"display_name": "MIT"}],
                }
            ],
        )
        bib = generate_bibtex(work)
        assert bib.startswith("@phdthesis{")
        assert "school={MIT}" in bib

    def test_no_pages_when_missing(self):
        bib = generate_bibtex(
            _work(biblio={"volume": None, "issue": None, "first_page": None, "last_page": None})
        )
        assert "pages=" not in bib
        assert "volume=" not in bib

    def test_arxiv_preprint_has_eprint(self):
        bib = generate_bibtex(
            _work(
                type="preprint",
                doi="https://doi.org/10.48550/arXiv.1706.03762",
            )
        )
        assert "eprint={1706.03762}" in bib
        assert "archiveprefix={arXiv}" in bib

    @pytest.mark.parametrize(
        ("overrides", "expected"),
        [
            (
                {"title": "ML & Drug Discovery: 100% Effective"},
                r"ML \& Drug Discovery: 100\% Effective",
            ),
            ({"title": "A_B #1 Study"}, r"A\_B \#1 Study"),
            ({"title": "A {NaCl} study"}, "A NaCl study"),
            ({"doi": "https://doi.org/10.1234/foo_bar"}, r"doi={10.1234/foo\_bar}"),
        ],
    )
    def test_special_chars_escaped(self, overrides, expected):
        bib = generate_bibtex(_work(**overrides))
        assert expected in bib
        assert bib.count("{") == bib.count("}")

    def test_dollar_backslash_caret_tilde_neutralized(self):
        bib = generate_bibtex(_work(title=r"Cost $5 and 50\50 a^b x~y"))
        assert r"\$5" in bib
        assert r"\textbackslash{}" in bib
        assert r"\textasciicircum{}" in bib
        assert r"\textasciitilde{}" in bib
        # No raw $ survives (only the escaped \$ form).
        assert "$" not in bib.replace(r"\$", "")
        # Braces stay balanced across the whole entry.
        assert bib.count("{") == bib.count("}")


class TestGenerateArxivBibtex:
    def test_default_preprint_fields(self):
        bib = generate_arxiv_bibtex(_arxiv_paper())
        assert bib.startswith("@misc{vaswani2017attention,")
        assert "eprint={1706.03762}" in bib
        # ID is 1706.03762v7, eprint strips the version suffix.
        assert "v7" not in bib.split("eprint=")[1].split(",")[0]
        assert "archiveprefix={arXiv}" in bib
        assert "primaryclass={cs.CL}" in bib
        assert "doi=" not in bib

    def test_published_is_article(self):
        bib = generate_arxiv_bibtex(
            _arxiv_paper(journal_ref="Advances in Neural Information Processing Systems 30 (2017)")
        )
        assert bib.startswith("@article{")
        assert "journal={Advances in Neural Information Processing Systems 30 (2017)}" in bib

    def test_doi_included_when_present(self):
        bib = generate_arxiv_bibtex(_arxiv_paper(doi="10.48550/arXiv.1706.03762"))
        assert "doi={10.48550/arXiv.1706.03762}" in bib

    def test_special_chars_escaped(self):
        bib = generate_arxiv_bibtex(_arxiv_paper(title="ML & Drug Discovery: 100% Effective"))
        assert r"ML \& Drug Discovery: 100\% Effective" in bib

    def test_particle_author(self):
        paper = _arxiv_paper(authors=[{"name": "Ludwig van den Berg", "affiliations": []}])
        bib = generate_arxiv_bibtex(paper)
        assert "author={van den Berg, Ludwig}" in bib

    def test_no_authors(self):
        paper = _arxiv_paper(authors=[])
        bib = generate_arxiv_bibtex(paper)
        assert "unknown2017" in bib
        assert "author=" not in bib


# ---------------------------------------------------------------------------
# bioRxiv BibTeX
# ---------------------------------------------------------------------------


class TestGenerateBiorxivBibtex:
    def test_default_preprint_fields(self):
        bib = generate_biorxiv_bibtex(_biorxiv_paper())
        assert bib.startswith("@misc{fujii2024great,")
        assert "publisher={bioRxiv}" in bib
        assert "doi={10.1101/2024.01.01.573838}" in bib
        assert r"\url{https://doi.org/10.1101/2024.01.01.573838}" in bib
        assert "year={2024}" in bib

    @pytest.mark.parametrize(
        ("overrides", "prefix", "present", "absent"),
        [
            ({"server": "medrxiv"}, "@misc{", ("publisher={medRxiv}",), ()),
            (
                {"published_doi": "10.1038/s41586-024-00001-1"},
                "@article{",
                ("doi={10.1038/s41586-024-00001-1}",),
                (),
            ),
            (
                {
                    "published_doi": "10.1038/s41422-020-0305-x",
                    "published_journal": "Cell Research",
                },
                "@article{",
                ("journal={Cell Research}",),
                (),
            ),
            (
                {"published_doi": "10.1038/x", "published_journal": None},
                "@article{",
                (),
                ("journal=",),
            ),
            (
                {"published_journal": "Stale Journal"},
                "@misc{",
                (),
                ("journal=",),
            ),
            (
                {"published_doi": "10.1038/x", "published_journal": "Genes & Development"},
                "@article{",
                (r"journal={Genes \& Development}",),
                (),
            ),
            (
                {"published_doi": "10.1038/x", "published_date": "2025-02-03"},
                "@article{fujii2025great,",
                ("year={2025}",),
                (),
            ),
            (
                {"published_doi": "10.1038/x", "published_date": None},
                "@article{",
                ("year={2024}",),
                (),
            ),
            (
                {"title": "Drug & Target: 100% Binding"},
                "@misc{",
                (r"Drug \& Target: 100\% Binding",),
                (),
            ),
            (
                {"authors": []},
                "@misc{unknown2024",
                (),
                ("author=",),
            ),
        ],
    )
    def test_field_overrides(self, overrides, prefix, present, absent):
        bib = generate_biorxiv_bibtex(_biorxiv_paper(**overrides))
        assert bib.startswith(prefix)
        for snippet in present:
            assert snippet in bib
        for snippet in absent:
            assert snippet not in bib


class TestCorporateAuthors:
    def test_openalex_consortium_brace_wrapped(self):
        work = {
            "type": "article",
            "title": "Observation of a New Particle",
            "publication_year": 2012,
            "authorships": [{"author": {"display_name": "The ATLAS Collaboration"}}],
            "biblio": {},
            "primary_location": {"source": {"display_name": "Physics Letters B"}},
            "ids": {},
        }
        bib = generate_bibtex(work)
        # Atomic: BibTeX must not split "Collaboration" off as a surname.
        assert "author={{The ATLAS Collaboration}}" in bib
        assert "Collaboration, The ATLAS" not in bib

    def test_arxiv_consortium_brace_wrapped(self):
        paper = {
            "id": "http://arxiv.org/abs/1207.7214v2",
            "title": "Observation of a New Particle",
            "published": "2012-07-31T00:00:00Z",
            "authors": [{"name": "The ATLAS Collaboration", "affiliations": []}],
            "primary_category": "hep-ex",
            "journal_ref": None,
            "doi": None,
        }
        bib = generate_arxiv_bibtex(paper)
        assert "author={{The ATLAS Collaboration}}" in bib

    def test_regular_author_not_wrapped(self):
        work = {
            "type": "article",
            "title": "A Study",
            "publication_year": 2020,
            "authorships": [{"author": {"display_name": "John Smith"}}],
            "biblio": {},
            "primary_location": {"source": {"display_name": "J"}},
            "ids": {},
        }
        bib = generate_bibtex(work)
        assert "author={Smith, John}" in bib


class TestAuthorEscaping:
    """Author names carry LaTeX specials in practice, and an unescaped one
    makes the whole .bib fail to compile ("Misplaced alignment tab character
    &"). Title/journal/doi were escaped from the start; the author path was
    not.
    """

    def test_ampersand_in_personal_name_is_escaped(self):
        out = bibtex._format_one_name("AT&T Labs")
        assert "&" not in out.replace(r"\&", "")
        assert r"\&" in out

    @pytest.mark.parametrize(
        ("raw", "must_not_contain"),
        [
            ("Cost & Co", "&"),
            ("Fifty % Group", "%"),
            ("Dollar $ Inc", "$"),
            ("Hash # Lab", "#"),
            ("Under_score Person", "_"),
        ],
    )
    def test_specials_never_survive_raw(self, raw, must_not_contain):
        out = bibtex._format_one_name(raw)
        # Every occurrence must be backslash-escaped.
        assert must_not_contain not in out.replace("\\" + must_not_contain, "")

    def test_org_names_are_escaped_inside_their_braces(self):
        out = bibtex._format_one_name("The R&D Collaboration")
        assert out.startswith("{") and out.endswith("}")
        assert r"\&" in out

    def test_diacritics_are_preserved(self):
        assert "Gutiérrez" in bibtex._format_one_name("Ana Gutiérrez")

    def test_particle_handling_survives_escaping(self):
        assert bibtex._format_one_name("Ludwig van Beethoven") == "van Beethoven, Ludwig"

    def test_full_entry_author_field_is_escaped(self):
        work = {
            "id": "W1",
            "type": "article",
            "title": "A Title",
            "publication_year": 2024,
            "authorships": [{"author": {"display_name": "AT&T Labs"}, "institutions": []}],
        }
        entry = bibtex.generate_bibtex(work)
        author_line = next(line for line in entry.splitlines() if "author=" in line)
        assert "&" not in author_line.replace(r"\&", "")


class TestDoiFieldIsAlwaysBare:
    """A ``doi=`` field must never contain a resolver URL.

    OpenAlex returns the DOI as ``https://doi.org/...`` and, for older records,
    over plain http. A local prefix test that only knows the https spelling
    emits ``doi={http://doi.org/10.x/y}``, which every BibTeX style then
    renders as ``https://doi.org/http://doi.org/10.x/y``. Routing through
    `doinorm.normalize` is what keeps all three generators honest.
    """

    @pytest.mark.parametrize(
        "raw",
        [
            "10.1234/xy",
            "https://doi.org/10.1234/xy",
            "http://doi.org/10.1234/xy",
            "https://dx.doi.org/10.1234/xy",
            "doi:10.1234/xy",
        ],
    )
    def test_openalex_generator(self, raw):
        bib = bibtex.generate_bibtex(
            {
                "type": "article",
                "title": "T",
                "publication_year": 2020,
                "doi": raw,
                "authorships": [{"author": {"display_name": "A B"}}],
            }
        )
        assert "doi={10.1234/xy}" in bib

    def test_arxiv_generator(self):
        bib = bibtex.generate_arxiv_bibtex(_arxiv_paper(doi="http://doi.org/10.1234/xy"))
        assert "doi={10.1234/xy}" in bib

    def test_biorxiv_generator_preprint_url_is_not_doubled(self):
        bib = bibtex.generate_biorxiv_bibtex(
            _biorxiv_paper(doi="https://doi.org/10.1101/2024.01.01.573838")
        )
        assert "doi={10.1101/2024.01.01.573838}" in bib
        assert r"howpublished={\url{https://doi.org/10.1101/2024.01.01.573838}}" in bib

    def test_biorxiv_generator_published_doi(self):
        bib = bibtex.generate_biorxiv_bibtex(
            _biorxiv_paper(published_doi="http://doi.org/10.1038/s41586-024-00001-1")
        )
        assert "doi={10.1038/s41586-024-00001-1}" in bib


class TestDoiEscaping:
    """A DOI must stay resolvable, so it is escaped narrowly rather than
    rewritten into prose — but an unescaped ``%`` comments out the rest of the
    file and an unmatched ``{`` swallows it."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("10.1038/nature12373", "10.1038/nature12373"),
            ("10.1234/a_b%c", r"10.1234/a\_b\%c"),
            ("10.1234/x{y}z", r"10.1234/x\{y\}z"),
            ("10.1234/a&b#c$d", r"10.1234/a\&b\#c\$d"),
        ],
    )
    def test_escapes(self, raw, expected):
        assert bibtex._escape_doi(raw) == expected

    def test_backslash_does_not_double_escape_its_own_braces(self):
        # Chained str.replace used to turn "\" into "\textbackslash{}" and
        # then escape those emitted braces again.
        assert bibtex._escape_doi("a\\b") == r"a\textbackslash{}b"

    def test_braces_balance_after_escaping(self):
        out = bibtex._escape_doi("10.1234/x{y}z")
        assert out.count("{") == out.count("}")


class TestEntryTypeMap:
    @pytest.mark.parametrize(("work_type", "entry_type"), sorted(bibtex._TYPE_MAP.items()))
    def test_every_mapped_type_renders(self, work_type, entry_type):
        bib = generate_bibtex(_work(type=work_type))
        assert bib.startswith(f"@{entry_type}{{")

    def test_null_type_is_other(self):
        assert generate_bibtex(_work(type=None)).startswith("@misc{")


class TestTitleCaseProtection:
    """Titles are double-braced so no .bst can case-fold an acronym away."""

    def test_openalex(self):
        assert "title={{Solubility of NaCl}}" in generate_bibtex(_work(title="Solubility of NaCl"))

    def test_arxiv(self):
        assert "title={{A DNA Study}}" in generate_arxiv_bibtex(_arxiv_paper(title="A DNA Study"))

    def test_biorxiv(self):
        assert "title={{A DNA Study}}" in generate_biorxiv_bibtex(
            _biorxiv_paper(title="A DNA Study")
        )

    def test_braces_still_balance(self):
        bib = generate_bibtex(_work(title="A {NaCl} & 100% study"))
        assert bib.count("{") == bib.count("}")


class TestFirstKeyWord:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("A Novel Approach", "novel"),
            # A digit inside a word distinguishes it; a wholly numeric token doesn't.
            ("3D Shape Analysis", "3d"),
            ("100 Years of Solitude", "years"),
            ("The And Of", "untitled"),
            ("深度学习", "untitled"),
            ("", "untitled"),
        ],
    )
    def test_word(self, title, expected):
        assert bibtex._first_key_word(title) == expected


class TestEscapeBibtex:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("plain text", "plain text"),
            ("A & B", r"A \& B"),
            ("50%", r"50\%"),
            ("$5", r"\$5"),
            ("#1", r"\#1"),
            ("a_b", r"a\_b"),
            ("a~b", r"a\textasciitilde{}b"),
            ("a^b", r"a\textasciicircum{}b"),
            # Braces are stripped, not escaped: this is prose, not a DOI.
            ("{NaCl}", "NaCl"),
            # The backslash is escaped before we emit any of our own.
            (r"50\50", r"50\textbackslash{}50"),
        ],
    )
    def test_escapes(self, raw, expected):
        assert bibtex._escape_bibtex(raw) == expected

    def test_emitted_braces_balance(self):
        out = bibtex._escape_bibtex(r"{a}\b~c^d")
        assert out.count("{") == out.count("}")


class TestArxivEprintFromDoi:
    @pytest.mark.parametrize(
        ("doi", "expected"),
        [
            ("10.48550/arXiv.1706.03762", "1706.03762"),
            ("10.48550/arxiv.1706.03762v2", "1706.03762"),
            # An old-style id keeps its archive path — splitting on "/" drops it.
            ("10.48550/arXiv.hep-th/9901001", "hep-th/9901001"),
            # "arxiv" in a suffix is not an arXiv DOI.
            ("10.1234/arxiv-mirror-x", ""),
            ("10.1038/nature12373", ""),
            ("", ""),
        ],
    )
    def test_extraction(self, doi, expected):
        assert bibtex._arxiv_eprint_from_doi(doi) == expected

    def test_old_style_doi_through_generator(self):
        bib = generate_bibtex(_work(type="preprint", doi="10.48550/arXiv.hep-th/9901001"))
        assert "eprint={hep-th/9901001}" in bib

    def test_arxiv_lookalike_doi_gets_a_url_not_an_eprint(self):
        bib = generate_bibtex(_work(type="preprint", doi="10.1234/arxiv-mirror-x"))
        assert "eprint=" not in bib
        assert r"howpublished={\url{https://doi.org/10.1234/arxiv-mirror-x}}" in bib


class TestNonArxivPreprintUrl:
    """``howpublished`` holds a resolvable URL, built from the normalized DOI."""

    def test_doi_becomes_a_resolver_url(self):
        bib = generate_bibtex(_work(type="preprint", doi="http://doi.org/10.1234/xy"))
        assert r"howpublished={\url{https://doi.org/10.1234/xy}}" in bib

    def test_no_doi_falls_back_to_the_openalex_landing_page(self):
        bib = generate_bibtex(
            _work(type="preprint", doi=None, ids={"openalex": "https://openalex.org/W123"})
        )
        assert r"howpublished={\url{https://openalex.org/W123}}" in bib

    def test_no_doi_and_no_ids_emits_no_empty_url(self):
        bib = generate_bibtex(_work(type="preprint", doi=None, ids={}))
        assert "howpublished=" not in bib

    def test_published_work_gets_no_howpublished(self):
        assert "howpublished=" not in generate_bibtex(_work())


class TestNullAndMissingFields:
    """OpenAlex emits explicit nulls rather than dropping keys; neither those
    nor a flat provider's missing key may crash a generator."""

    def test_null_year_stays_out_of_the_key(self):
        key = _generate_key(_work(publication_year=None))
        assert "None" not in key
        assert key == "smithtest"

    @pytest.mark.parametrize(
        ("authorships", "expected_author"),
        [
            ([{"author": None}], None),
            ([{"author": {"display_name": None}}], None),
            (
                [{"author": {"display_name": None}}, {"author": {"display_name": "Jane Doe"}}],
                "author={Doe, Jane}",
            ),
        ],
    )
    def test_null_author_fields(self, authorships, expected_author):
        bib = generate_bibtex(_work(authorships=authorships))
        if expected_author is None:
            assert "author=" not in bib
        else:
            assert expected_author in bib

    @pytest.mark.parametrize("authorships", [None, [None]])
    def test_dissertation_survives_null_authorships(self, authorships):
        """Both a null list and a null element of the list must not raise."""
        bib = generate_bibtex(_work(type="dissertation", authorships=authorships))
        assert bib.startswith("@phdthesis{unknown2022test,")
        assert "school=" not in bib

    @pytest.mark.parametrize(
        "authorships",
        [
            [
                {"author": {"display_name": "Jane Doe"}, "institutions": [None]},
                {"author": {"display_name": "J S"}, "institutions": [{"display_name": "MIT"}]},
            ],
            [
                {"author": {"display_name": "Jane Doe"}, "institutions": None},
                {"author": {"display_name": "J R"}, "institutions": [{"display_name": None}]},
                {"author": {"display_name": "J S"}, "institutions": [{"display_name": "MIT"}]},
            ],
        ],
    )
    def test_dissertation_skips_null_or_nameless_institutions(self, authorships):
        bib = generate_bibtex(_work(type="dissertation", authorships=authorships))
        assert "school={MIT}" in bib

    @pytest.mark.parametrize(
        ("biblio", "expected"),
        [
            ({"first_page": 10, "last_page": 20}, "pages={10--20}"),
            ({"first_page": 10}, "pages={10}"),
        ],
    )
    def test_integer_page_numbers(self, biblio, expected):
        # OpenAlex biblio values are strings, but an int must not raise.
        assert expected in generate_bibtex(_work(biblio=biblio))

    def test_null_containers(self):
        bib = generate_bibtex(
            _work(biblio=None, primary_location=None, ids=None, title=None, doi=None)
        )
        assert bib.startswith("@article{smith2022untitled,")
        assert "title={{}}" in bib

    @pytest.mark.parametrize("field", ["title", "published", "id", "doi", "primary_category"])
    def test_arxiv_null_field(self, field):
        assert generate_arxiv_bibtex(_arxiv_paper(**{field: None})).startswith("@misc{")

    def test_arxiv_null_author_name(self):
        bib = generate_arxiv_bibtex(_arxiv_paper(authors=[{"name": None}]))
        assert "author=" not in bib
        assert bib.startswith("@misc{unknown2017attention,")

    def test_arxiv_bare_id_without_abs_path(self):
        bib = generate_arxiv_bibtex(_arxiv_paper(id="1706.03762v7"))
        assert "eprint={1706.03762}" in bib

    @pytest.mark.parametrize("field", ["title", "date", "doi", "server", "authors"])
    def test_biorxiv_null_field(self, field):
        assert generate_biorxiv_bibtex(_biorxiv_paper(**{field: None})).startswith("@misc{")

    def test_biorxiv_null_server_defaults_to_biorxiv(self):
        assert "publisher={bioRxiv}" in generate_biorxiv_bibtex(_biorxiv_paper(server=None))

    @pytest.mark.parametrize(
        "work",
        [
            {},
            {"type": ["article"], "title": ["List title"], "doi": 42},
            {"type": "dissertation", "authorships": "not a list", "biblio": ["not a dict"]},
            {
                "type": "dissertation",
                "authorships": [
                    "bare string",
                    {"author": "not a dict", "institutions": "not a list"},
                    {"author": {"display_name": 42}, "institutions": ["bare", {"display_name": 9}]},
                ],
                "primary_location": ["not a dict"],
            },
            {
                "type": "preprint",
                "doi": None,
                "primary_location": {"source": "not a dict"},
                "ids": ["not a dict"],
            },
            {
                "type": "preprint",
                "doi": None,
                "ids": {"openalex": 12345},
            },
        ],
    )
    def test_a_wrong_shaped_openalex_record_degrades_instead_of_raising(self, work):
        """OpenAlex works are cached verbatim as untyped JSON."""
        entry = generate_bibtex(work)
        assert entry.startswith("@")
        assert entry.endswith("}")

    @pytest.mark.parametrize("bad", [True, False, 0, 1.5, ["1"], {"raw": "1"}])
    def test_non_scalar_biblio_values_are_dropped_rather_than_stringified(self, bad):
        """``str(bad)`` would print ``True`` or a Python repr into the entry."""
        entry = generate_bibtex(
            _work(biblio={"volume": bad, "issue": bad, "first_page": bad, "last_page": bad})
        )
        assert "volume=" not in entry
        assert "number=" not in entry
        assert "pages=" not in entry

    def test_wrong_shaped_flat_records_degrade_instead_of_raising(self):
        bad = {
            "title": ["not a string"],
            "authors": ["not a dict", {"name": 42}],
            "editors": "not a list",
            "published": 2024,
            "date": 2024,
            "year": 2024,
            "doi": 42,
            "published_doi": 42,
            "journal_ref": 42,
            "primary_category": 42,
            "volume_type": "journal",
            "journal_volume": {"raw": "1"},
            "journal_issue": True,
        }
        assert generate_arxiv_bibtex(bad).startswith("@misc{")
        assert generate_biorxiv_bibtex(bad).startswith("@misc{")
        acl_entry = generate_acl_bibtex(bad)
        assert acl_entry.startswith("@article{")
        assert "volume=" not in acl_entry
        assert "number=" not in acl_entry


class TestLiteralFieldHygiene:
    """Every prose-shaped value routes through `_escape_bibtex`."""

    def test_whitespace_collapses_to_one_line(self):
        # Atom feeds wrap a long title/journal_ref across lines.
        bib = generate_arxiv_bibtex(
            _arxiv_paper(title="A Long\n   Wrapped   Title", journal_ref="J. Phys.\n  A 42 (2017)")
        )
        assert "title={{A Long Wrapped Title}}" in bib
        assert "journal={J. Phys. A 42 (2017)}" in bib
        # One field per line survives.
        assert all(line.startswith("  ") for line in bib.splitlines()[1:-1])

    def test_biblio_values_are_escaped(self):
        bib = generate_bibtex(
            _work(
                biblio={"volume": "1 & 2", "issue": "S_1", "first_page": "e100%", "last_page": "1"}
            )
        )
        assert r"volume={1 \& 2}" in bib
        assert r"number={S\_1}" in bib
        assert r"pages={e100\%--1}" in bib

    def test_year_field_is_digits_or_absent(self):
        assert "year={2022}" in generate_bibtex(_work())
        assert "year=" not in generate_bibtex(_work(publication_year="n.d."))
        assert "year=" not in generate_bibtex(_work(publication_year=None))

    def test_flat_year_field_is_digits_or_absent(self):
        assert "year={2024}" in generate_biorxiv_bibtex(_biorxiv_paper())
        assert "year=" not in generate_biorxiv_bibtex(_biorxiv_paper(date="n.d."))
        assert "year=" not in generate_arxiv_bibtex(_arxiv_paper(published="soon"))


class TestOpenAlexTypeVocabulary:
    """`_TYPE_MAP` is keyed on OpenAlex's `type`, which replaced the Crossref
    spellings in 2023; `type_crossref` no longer exists on the work object."""

    _CROSSREF_ONLY = ("proceedings-article", "posted-content", "monograph", "proceedings")

    @pytest.mark.parametrize("work_type", _CROSSREF_ONLY)
    def test_no_crossref_only_keys(self, work_type):
        assert work_type not in bibtex._TYPE_MAP

    def test_every_target_is_a_real_bibtex_entry_type(self):
        assert set(bibtex._TYPE_MAP.values()) <= {
            "article",
            "book",
            "booklet",
            "inbook",
            "incollection",
            "inproceedings",
            "manual",
            "mastersthesis",
            "misc",
            "phdthesis",
            "proceedings",
            "techreport",
            "unpublished",
        }

    def test_conference_paper_takes_the_venue_as_booktitle(self):
        bib = generate_bibtex(_work(type="conference-paper"))
        assert bib.startswith("@inproceedings{")
        assert "booktitle={Test Journal}" in bib
        assert "journal=" not in bib

    @pytest.mark.parametrize(
        ("work_type", "entry_type"),
        [
            ("conference-abstract", "misc"),
            ("reference-entry", "incollection"),
            ("book-review", "article"),
            ("retraction", "article"),
            ("data-paper", "article"),
            ("software-paper", "article"),
            ("software", "misc"),
            ("paratext", "misc"),
            ("libguides", "misc"),
            ("peer-review", "misc"),
            ("supplementary-materials", "misc"),
        ],
    )
    def test_types_added_since_the_crossref_vocabulary(self, work_type, entry_type):
        assert generate_bibtex(_work(type=work_type)).startswith(f"@{entry_type}{{")

    def test_only_a_preprint_gets_preprint_fields(self):
        # The eprint/howpublished block keys on the work type, not on @misc:
        # a dataset is @misc too and must not claim to be a preprint.
        bib = generate_bibtex(_work(type="dataset", doi="10.48550/arXiv.1706.03762"))
        assert bib.startswith("@misc{")
        assert "eprint=" not in bib
        assert "howpublished=" not in bib


class TestParticleDetection:
    """Wordlist for capitalized particles, BibTeX's case rule for the rest."""

    @pytest.mark.parametrize(
        ("name", "key", "field"),
        [
            # Lowercase particles outside the wordlist, via the case rule.
            ("Thays da Costa", "dacosta", "da Costa, Thays"),
            ("Ana do Nascimento", "donascimento", "do Nascimento, Ana"),
            ("Jan ter Braak", "terbraak", "ter Braak, Jan"),
            ("Hans zur Hausen", "zurhausen", "zur Hausen, Hans"),
            # Capitalized particles, via the wordlist.
            ("Derek Van Tilborg", "vantilborg", "Van Tilborg, Derek"),
            ("Raul Carretero De La Hoz", "delahoz", "De La Hoz, Raul Carretero"),
        ],
    )
    def test_particles_are_kept_with_the_surname(self, name, key, field):
        assert _extract_last_name(name) == key
        assert bibtex._format_one_name(name) == field

    @pytest.mark.parametrize(
        ("name", "key"),
        [
            # Real OpenAlex records: capitalized tokens that are given names,
            # not particles. Adding them to the wordlist would break these.
            ("Bin Feng", "feng"),
            ("Jun Du Li", "li"),
            # An initial is capitalized, so the case rule leaves it alone.
            ("Katharine E. Heintz", "heintz"),
        ],
    )
    def test_capitalized_tokens_are_not_particles(self, name, key):
        assert _extract_last_name(name) == key

    def test_all_lowercase_name_does_not_collapse(self):
        # Without the surname-case gate, every token would read as a particle.
        assert _extract_last_name("john smith") == "smith"
        assert bibtex._format_one_name("john smith") == "smith, john"

    def test_non_cased_script_falls_back_to_the_wordlist(self):
        # `isupper()` is False for a Han character, so the case rule is off.
        assert _extract_last_name("Wei 李") == "unknown"


class TestTitleStopwords:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            # Romance article — 1.3% of sampled OpenAlex titles started with one.
            ("La dimensione internazionale", "dimensione"),
            ("Der Aufbau der Materie", "aufbau"),
            # English closed-class words beyond articles.
            ("From Regional Topology to Point-Class Topology", "regional"),
            ("What drives corporate venturing", "drives"),
            ("How team strategy influences value", "team"),
            ("Some developments in opinions", "developments"),
            # A hyphenated compound is one word, not its prefix.
            ("Pre-exposure Prophylaxis Knowledge", "preexposure"),
            ("Top-k Retrieval for Management", "topk"),
            ("AI-based tracking of symbols", "aibased"),
            # A possessive stays attached; a Romance elision does not.
            ("World's tiniest combustion chambers", "worlds"),
            ("L'exil de Ciceron", "exil"),
            ("D'une philosophie", "philosophie"),
            # Nothing significant left.
            ("The And Of", "untitled"),
            ("深度学习", "untitled"),
        ],
    )
    def test_first_key_word(self, title, expected):
        assert bibtex._first_key_word(title) == expected

    def test_stopwords_are_lowercase_and_ascii(self):
        # They are matched against a folded, lowercased token.
        assert all(w.isascii() and w.islower() for w in bibtex._TITLE_SKIP)


class TestUrlEncoding:
    """`\\url{}` takes verbatim catcodes, so a backslash escape would land in
    the link target; the fatal characters are percent-encoded instead."""

    def test_underscore_is_percent_encoded_in_the_url_but_escaped_in_the_doi(self):
        bib = generate_biorxiv_bibtex(_biorxiv_paper(doi="10.1101/a_b"))
        assert r"doi={10.1101/a\_b}" in bib
        assert r"howpublished={\url{https://doi.org/10.1101/a%5Fb}}" in bib

    @pytest.mark.parametrize(
        ("raw", "encoded"),
        [("a%b", "a%25b"), ("a#b", "a%23b"), ("a{b", "a%7Bb"), ("a&b", "a%26b")],
    )
    def test_fatal_characters_are_encoded(self, raw, encoded):
        bib = generate_biorxiv_bibtex(_biorxiv_paper(doi=f"10.1101/{raw}"))
        assert f"url{{https://doi.org/10.1101/{encoded}}}" in bib

    def test_plain_url_is_untouched(self):
        bib = generate_biorxiv_bibtex(_biorxiv_paper())
        assert r"howpublished={\url{https://doi.org/10.1101/2024.01.01.573838}}" in bib


class TestNamesEmptiedByEscaping:
    """A name can survive the blank check and still escape to nothing."""

    @pytest.mark.parametrize("raw", ["{", "}", "{}", "   {}   "])
    def test_brace_only_name_is_dropped(self, raw):
        assert bibtex._format_one_name(raw) == ""
        bib = generate_bibtex(_work(authorships=[{"author": {"display_name": raw}}]))
        assert "author=" not in bib

    def test_it_does_not_leave_a_dangling_and(self):
        bib = generate_bibtex(
            _work(
                authorships=[
                    {"author": {"display_name": "{"}},
                    {"author": {"display_name": "Jane Doe"}},
                ]
            )
        )
        assert "author={Doe, Jane}" in bib


class TestGenerateCrossrefBibtex:
    """The fourth generator, reading Crossref's own type vocabulary.

    Its riskiest property is the one a shared map would break: `journal-article`
    and `proceedings-article` are spellings `_TYPE_MAP` does not carry, so
    reading them through the OpenAlex map yields @misc for every real paper.
    """

    @pytest.mark.parametrize(
        ("crossref_type", "entry_type"),
        [
            ("journal-article", "article"),
            ("proceedings-article", "inproceedings"),
            ("book-chapter", "incollection"),
            ("book-section", "incollection"),
            ("monograph", "book"),
            ("edited-book", "book"),
            ("dissertation", "phdthesis"),
            ("report", "techreport"),
            ("posted-content", "misc"),
            ("dataset", "misc"),
            # Unlisted, and OpenAlex's own spellings, all fall through to @misc.
            ("journal-issue", "misc"),
            ("conference-paper", "misc"),
            ("preprint", "misc"),
            (None, "misc"),
            (123, "misc"),
        ],
    )
    def test_entry_type_comes_from_crossrefs_vocabulary(self, crossref_type, entry_type):
        work = {"type": crossref_type, "title": ["A Study"], "DOI": "10.1234/x"}
        assert bibtex.generate_crossref_bibtex(work, year=2020).startswith(f"@{entry_type}{{")

    @pytest.mark.parametrize(
        ("crossref_type", "expected"),
        [
            ("journal-article", "journal={Nature}"),
            ("proceedings-article", "booktitle={Nature}"),
        ],
    )
    def test_venue_field_follows_the_entry_type(self, crossref_type, expected):
        work = {
            "type": crossref_type,
            "title": ["T"],
            "container-title": ["Nature"],
            "DOI": "10.1234/x",
        }
        assert expected in bibtex.generate_crossref_bibtex(work, year=2020)

    def test_thesis_takes_its_school_from_institution(self):
        """Crossref's real shape: a list of objects, not the strings elsewhere.

        `title` and `container-title` are lists of strings, so a reader that
        treats `institution` alike drops every dissertation's `school`.
        """
        work = {
            "type": "dissertation",
            "title": ["T"],
            "institution": [{"name": "MIT", "place": ["Cambridge, MA"]}],
        }
        assert "school={MIT}" in bibtex.generate_crossref_bibtex(work, year=2020)

    @pytest.mark.parametrize(
        ("institution", "expected"),
        [
            ("MIT", "school={MIT}"),
            ([{"place": ["Cambridge"]}, {"name": "MIT"}], "school={MIT}"),
            ([{"name": 7}], None),
            ([], None),
            (None, None),
        ],
    )
    def test_a_wrong_shaped_institution_drops_the_field_rather_than_raising(
        self, institution, expected
    ):
        """Nothing below a Crossref `message` is typed, and `_escape_bibtex` raises."""
        work = {"type": "dissertation", "title": ["T"], "institution": institution}
        out = bibtex.generate_crossref_bibtex(work, year=2020)
        if expected is None:
            assert "school=" not in out
        else:
            assert expected in out

    def test_a_non_string_publisher_is_dropped_rather_than_stringified(self):
        """`str(publisher)` would print a Python repr into the entry."""
        work = {"type": "report", "title": ["T"], "publisher": {"name": "NIST"}}
        out = bibtex.generate_crossref_bibtex(work, year=2020)
        assert "publisher=" not in out
        assert "institution=" not in out

    @pytest.mark.parametrize(
        ("page", "expected"),
        [
            ("270-273", "pages={270--273}"),
            ("270–273", "pages={270--273}"),
            ("270 - 273", "pages={270--273}"),
            # A single page and an article number are ranges of nothing.
            ("e1234", "pages={e1234}"),
            ("42", "pages={42}"),
        ],
    )
    def test_page_string_becomes_a_bibtex_range(self, page, expected):
        work = {"type": "journal-article", "title": ["T"], "page": page}
        assert expected in bibtex.generate_crossref_bibtex(work, year=2020)

    @pytest.mark.parametrize("page", ["", "   ", None, 42])
    def test_no_pages_field_for_a_missing_or_wrong_shaped_page(self, page):
        work = {"type": "journal-article", "title": ["T"], "page": page}
        assert "pages=" not in bibtex.generate_crossref_bibtex(work, year=2020)

    @pytest.mark.parametrize(
        ("extra", "expected"),
        [
            ({"container-title": ["NBER Working Papers"]}, "institution={NBER Working Papers}"),
            ({"publisher": "NBER"}, "institution={NBER}"),
        ],
    )
    def test_report_names_its_institution_from_the_venue_or_publisher(self, extra, expected):
        """A techreport's issuer is a `container-title` for some deposits and a
        `publisher` for others; either alone leaves the entry unattributed."""
        work = {"type": "report", "title": ["T"], **extra}
        assert expected in bibtex.generate_crossref_bibtex(work, year=2020)

    @pytest.mark.parametrize(
        ("work_type", "doi", "year", "present", "absent"),
        [
            (
                "posted-content",
                "10.1101/2024.01.01.123",
                2024,
                (r"howpublished={\url{https://doi.org/10.1101/2024.01.01.123}}",),
                (),
            ),
            (
                "posted-content",
                "10.48550/arXiv.2301.00001",
                2023,
                ("eprint={2301.00001}", "archiveprefix={arXiv}"),
                ("howpublished",),
            ),
            (
                "journal-article",
                "10.1234/x",
                2020,
                (),
                ("howpublished",),
            ),
        ],
    )
    def test_preprint_locator_fields(self, work_type, doi, year, present, absent):
        work = {"type": work_type, "title": ["T"], "DOI": doi}
        entry = bibtex.generate_crossref_bibtex(work, year=year)
        for snippet in present:
            assert snippet in entry
        for snippet in absent:
            assert snippet not in entry

    def test_key_falls_back_when_there_is_no_author_or_year(self):
        work = {"type": "journal-article", "title": ["The Study of Things"]}
        assert bibtex.generate_crossref_bibtex(work, year=None).startswith("@article{unknownstudy,")

    @pytest.mark.parametrize("year", [None, "", "abc", "20x0", float("nan")])
    def test_a_non_numeric_year_drops_out_rather_than_printing(self, year):
        """`_key_year` gates the key and the field alike — keys stay [a-z0-9]."""
        entry = bibtex.generate_crossref_bibtex(
            {"type": "journal-article", "title": ["T"]}, year=year
        )
        assert "year=" not in entry
        assert "None" not in entry

    @pytest.mark.parametrize(
        "work",
        [
            {},
            {"title": "A bare string, not a list"},
            {"title": [None, 42], "author": "not a list", "DOI": 42},
            {"author": [None, "x", {"given": "Ada"}], "container-title": []},
            {"volume": 14, "issue": 3, "publisher": 99},
        ],
    )
    def test_a_wrong_shaped_record_degrades_instead_of_raising(self, work):
        """Nothing below a Crossref `message` is typed, and this reads it directly."""
        entry = bibtex.generate_crossref_bibtex(work, year=2020)
        assert entry.startswith("@misc{")
        assert entry.endswith("}")

    def test_every_field_value_is_escaped(self):
        work = {
            "type": "journal-article",
            "title": ["Cost & Effect: 50% of $X"],
            "container-title": ["Journal of C_S"],
            "publisher": "A&M",
            "author": [{"given": "A&B", "family": "C_D"}],
        }
        entry = bibtex.generate_crossref_bibtex(work, year=2020)
        assert r"\&" in entry and r"\%" in entry and r"\$" in entry and r"\_" in entry
        # An unescaped special would be the only bare one left.
        assert " & " not in entry


def _acl_paper(**overrides):
    paper = {
        "anthology_id": "P16-1160",
        "title": "A Character-level Decoder",
        "authors": [{"name": "Junyoung Chung"}, {"name": "Kyunghyun Cho"}],
        "editors": [{"name": "Katrin Erk"}, {"name": "Noah A. Smith"}],
        "booktitle": "Proceedings of the 54th Annual Meeting of the ACL",
        "volume_type": "proceedings",
        "journal_volume": None,
        "journal_issue": None,
        "publisher": "Association for Computational Linguistics",
        "address": "Berlin, Germany",
        "month": "August",
        "year": "2016",
        "pages": "1693\u20131703",
        "doi": "10.18653/v1/P16-1160",
        "url": "https://aclanthology.org/P16-1160/",
    }
    paper.update(overrides)
    return paper


class TestGenerateAclBibtex:
    def test_inproceedings(self):
        entry = generate_acl_bibtex(_acl_paper())

        assert entry.startswith("@inproceedings{chung2016characterlevel,")
        assert "author={Chung, Junyoung and Cho, Kyunghyun}" in entry
        assert "editor={Erk, Katrin and Smith, Noah A.}" in entry
        assert "booktitle={Proceedings of the 54th Annual Meeting of the ACL}" in entry
        assert "  month=aug," in entry
        assert "address={Berlin, Germany}" in entry
        assert "pages={1693--1703}" in entry
        assert "doi={10.18653/v1/P16-1160}" in entry
        assert "url=" not in entry

    def test_journal_volume_is_an_article(self):
        entry = generate_acl_bibtex(
            _acl_paper(
                volume_type="journal",
                booktitle="Computational Linguistics, Volume 49, Issue 1 - March 2023",
                journal_volume="49",
                journal_issue="1",
            )
        )

        assert entry.startswith("@article{")
        assert "journal={Computational Linguistics}" in entry
        assert "volume={49}" in entry
        assert "number={1}" in entry
        assert "booktitle=" not in entry
        assert "editor=" not in entry

    def test_a_month_range_is_an_escaped_literal(self):
        assert "month={July–August}" in generate_acl_bibtex(_acl_paper(month="July–August"))

    def test_front_matter_keys_on_its_first_editor(self):
        entry = generate_acl_bibtex(_acl_paper(authors=[], title="Proceedings of ACL 2016"))

        assert entry.startswith("@inproceedings{erk2016proceedings,")
        assert "author=" not in entry

    def test_a_paper_without_a_doi_carries_its_anthology_url(self):
        entry = generate_acl_bibtex(_acl_paper(doi=None))

        assert "url={https://aclanthology.org/P16-1160/}" in entry
        assert "doi=" not in entry

    def test_nulls_drop_their_fields(self):
        entry = generate_acl_bibtex(
            {"title": "T", "authors": [], "editors": [], "year": None, "month": None}
        )

        assert entry == "@inproceedings{unknownt,\n  title={{T}}\n}"
