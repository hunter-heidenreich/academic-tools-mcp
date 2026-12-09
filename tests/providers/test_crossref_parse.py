"""Unit tests for ``providers/crossref_parse.py``."""

import pytest

from academic_tools_mcp.providers import crossref, crossref_parse


def test_crossref_reexports_public_parse_helpers() -> None:
    for name in (
        "canonical_doi",
        "author_name",
        "institution_name",
        "abstract_text",
        "retracts",
        "updates",
        "relations",
    ):
        assert getattr(crossref, name) is getattr(crossref_parse, name)


def test_crossref_parse_message_of() -> None:
    assert crossref_parse._message_of({"message": {"DOI": "10.1/x"}}) == {"DOI": "10.1/x"}
    assert crossref_parse._message_of({"message": []}) is None


_RETRACTED = {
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
            "DOI": "10.1016/S0140-6736(10)60175-4",
            "type": "retraction",
            "label": "Retraction",
            "source": "retraction-watch",
            "updated": {"date-parts": [[2010, 2, 6]]},
        },
    ],
}


class TestRetracts:
    """Which Crossmark update types leave a paper uncitable. Sampled live, 200
    ``is-update:true`` works carry correction, retraction, erratum, new_version,
    new_edition, corrigendum, clarification, expression_of_concern and withdrawal —
    so the withdrawing class is not hypothetical, and reading only ``retraction``
    clears a withdrawn paper.
    """

    @pytest.mark.parametrize(
        "update_type", ["retraction", "partial_retraction", "withdrawal", "removal"]
    )
    def test_the_withdrawing_class(self, update_type):
        assert crossref_parse.retracts(update_type) is True

    @pytest.mark.parametrize(
        "update_type",
        [
            "correction",
            "corrigendum",
            "erratum",
            "expression_of_concern",
            "clarification",
            "addendum",
            "new_edition",
            "new_version",
        ],
    )
    def test_the_amending_class(self, update_type):
        assert crossref_parse.retracts(update_type) is False

    @pytest.mark.parametrize("spelling", ["Retraction", " retraction ", "partial-retraction"])
    def test_deposit_spelling_does_not_decide_it(self, spelling):
        """Deposited by hand, so case and a hyphen for the underscore both occur."""
        assert crossref_parse.retracts(spelling) is True

    def test_an_unknown_type_does_not_set_the_flag(self):
        """A vocabulary Crossref grows later reaches the agent through `updates`;
        inventing a verdict for it would be the wrong direction to guess in."""
        assert crossref_parse.retracts("something_new") is False


class TestUpdates:
    def test_reads_every_notice(self):
        found = crossref_parse.updates(_RETRACTED)
        assert [u["type"] for u in found] == ["correction", "retraction"]
        assert [u["source"] for u in found] == ["retraction-watch", "retraction-watch"]

    def test_the_notice_doi_is_canonical(self):
        """So it correlates with every other DOI this server hands back."""
        assert crossref_parse.updates(_RETRACTED)[1]["doi"] == "10.1016/s0140-6736(10)60175-4"

    def test_the_raw_date_parts_ride_along(self):
        """The year walk is `app.crossref_date`'s, a layer above this module."""
        assert crossref_parse.updates(_RETRACTED)[0]["updated"] == {"date-parts": [[2004, 3, 6]]}

    def test_a_work_with_no_notices_is_empty(self):
        assert crossref_parse.updates({"DOI": "10.1234/x"}) == []

    @pytest.mark.parametrize("raw", [None, 7, "retraction", {}, [], [None], [7], ["x"]])
    def test_a_wrong_shape_degrades(self, raw):
        assert crossref_parse.updates({"updated-by": raw}) == []

    @pytest.mark.parametrize(
        "entry",
        [
            {"type": "retraction"},  # no DOI
            {"DOI": "10.1/x"},  # no type
            {"DOI": "", "type": "retraction"},  # empty DOI
            {"DOI": 7, "type": "retraction"},
            {"DOI": "10.1/x", "type": 7},
        ],
    )
    def test_an_entry_missing_either_required_field_is_dropped(self, entry):
        assert crossref_parse.updates({"updated-by": [entry]}) == []

    def test_optional_fields_degrade_to_none(self):
        found = crossref_parse.updates({"updated-by": [{"DOI": "10.1/x", "type": "retraction"}]})
        assert found[0]["label"] is None
        assert found[0]["source"] is None
        assert found[0]["updated"] == {}


class TestRelations:
    def test_reads_the_hashmap(self):
        """Crossref deposits `relation` as a map of name to list, not the flat
        list `author` and `title` carry."""
        work = {
            "relation": {
                "is-preprint-of": [
                    {"id-type": "doi", "id": "10.1364/OE.572415", "asserted-by": "subject"}
                ]
            }
        }
        assert crossref_parse.relations(work) == {"is-preprint-of": ["10.1364/oe.572415"]}

    def test_keeps_every_named_relation(self):
        work = {
            "relation": {
                "references": [{"id-type": "doi", "id": "10.2337/ds24-0025"}],
                "is-preprint-of": [{"id-type": "doi", "id": "10.2337/ds24-0025"}],
            }
        }
        assert set(crossref_parse.relations(work)) == {"references", "is-preprint-of"}

    def test_non_doi_ids_are_dropped(self):
        """Every consumer downstream takes a DOI."""
        work = {"relation": {"is-same-as": [{"id-type": "issn", "id": "1234-5678"}]}}
        assert crossref_parse.relations(work) == {}

    def test_an_empty_relation_map_is_empty(self):
        """The common case: publisher deposit is thin."""
        assert crossref_parse.relations({"relation": {}}) == {}

    @pytest.mark.parametrize("raw", [None, 7, [], "is-preprint-of"])
    def test_a_wrong_shape_degrades(self, raw):
        assert crossref_parse.relations({"relation": raw}) == {}

    @pytest.mark.parametrize("entries", [None, 7, {}, [None], [7], [{}], [{"id": "10.1/x"}]])
    def test_wrong_shaped_entries_degrade(self, entries):
        assert crossref_parse.relations({"relation": {"is-preprint-of": entries}}) == {}


class TestAuthorName:
    """The Crossref name shape, single-homed here so `bibtex`'s surname rule and
    `get_paper_authors`' name field cannot disagree about one name."""

    @pytest.mark.parametrize(
        ("author", "expected"),
        [
            ({"given": "Ada", "family": "Lovelace"}, "Ada Lovelace"),
            ({"family": "Lovelace"}, "Lovelace"),
            ({"given": "Ada", "family": "van Beethoven"}, "Ada van Beethoven"),
            # An organisation deposits a single `name`.
            ({"name": "The Consortium"}, "The Consortium"),
            # A `family` wins over a stray `name`.
            ({"family": "Lovelace", "name": "Org"}, "Lovelace"),
            # Untyped JSON: every wrong shape degrades to "", never raises.
            ({}, ""),
            ({"given": "Ada"}, ""),
            ({"family": 42}, ""),
            ({"family": ""}, ""),
            ({"given": 42, "family": "Lovelace"}, "Lovelace"),
            ({"name": 42}, ""),
            (None, ""),
            ("not a dict", ""),
            ([], ""),
        ],
    )
    def test_name_shapes(self, author, expected):
        assert crossref_parse.author_name(author) == expected


class TestAbstractText:
    """Crossref deposits JATS markup, so the stored value is not readable text.

    The counterpart of `openalex.reconstruct_abstract`, and here for the same
    reason: rendering the provider's storage format is the provider's business.
    """

    def test_strips_tags_unescapes_entities_and_collapses_whitespace(self):
        raw = "<jats:p>Since  the\n outbreak &amp; onwards, a &lt;large&gt; number.</jats:p>"
        assert crossref_parse.abstract_text({"abstract": raw}) == (
            "Since the outbreak & onwards, a <large> number."
        )

    def test_drops_the_label_but_keeps_a_structured_abstracts_sections(self):
        """`<jats:title>Abstract</jats:title>` names the field; `Background`
        names a section and is part of the text."""
        labelled = "<jats:title>Abstract</jats:title><jats:p>Body.</jats:p>"
        structured = (
            "<jats:sec><jats:title>Background</jats:title><jats:p>Body.</jats:p></jats:sec>"
        )
        assert crossref_parse.abstract_text({"abstract": labelled}) == "Body."
        assert crossref_parse.abstract_text({"abstract": structured}) == "Background Body."

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "",
            42,
            [],
            {"nested": "dict"},
            # Markup with no text is not an abstract.
            "<jats:p></jats:p>",
            "   ",
        ],
    )
    def test_absent_or_wrong_shaped_returns_none(self, raw):
        assert crossref_parse.abstract_text({"abstract": raw}) is None

    def test_missing_key_returns_none(self):
        assert crossref_parse.abstract_text({}) is None


class TestInstitutionName:
    """`institution` is a list of *objects*, unlike the string lists beside it.

    A reader that treats it like `title` or `container-title` silently drops
    every dissertation's awarding school, which is why the accessor lives here
    rather than being open-coded by `bibtex`.
    """

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ([{"name": "MIT", "place": ["Cambridge, MA"]}], "MIT"),
            ({"name": "MIT"}, "MIT"),
            ("MIT", "MIT"),
            # Some deposits carry a place-only entry ahead of the named one.
            ([{"place": ["Cambridge"]}, {"name": "MIT"}], "MIT"),
            ([], ""),
            ([{"name": 7}], ""),
            ({"place": ["Cambridge"]}, ""),
            (None, ""),
            (7, ""),
        ],
    )
    def test_pulls_the_name_out_of_every_shape_crossref_deposits(self, value, expected):
        assert crossref_parse.institution_name(value) == expected


class TestWorkDate:
    """Unit coverage for ``crossref_parse.work_date``."""

    @pytest.mark.parametrize(
        ("work", "expected"),
        [
            ({"posted": {"date-parts": [[2025, 11, 3]]}}, (2025, "2025-11-03")),
            (
                {"issued": {"date-parts": [[2024]]}, "posted": {"date-parts": [[2023]]}},
                (2024, "2024"),
            ),
            ({"issued": {"date-parts": None}}, (None, None)),
            ({"issued": {"date-parts": []}}, (None, None)),
            ({"issued": {"date-parts": [[None]]}}, (None, None)),
            ({"issued": {"date-parts": [[True, False, True]]}}, (None, None)),
            ({"issued": {"date-parts": [[2024, True, 3]]}}, (2024, "2024")),
            ({"issued": {"date-parts": [[2024, 5, False]]}}, (2024, "2024-05")),
            ({}, (None, None)),
        ],
    )
    def test_work_date(self, work, expected) -> None:
        assert crossref_parse.work_date(work) == expected
