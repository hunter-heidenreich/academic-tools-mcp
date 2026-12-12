"""Hypothesis property tests for ``providers/openreview_parse.py``."""

from __future__ import annotations

from hypothesis import given, strategies as st

from academic_tools_mcp.providers import openreview_parse

_JSON_ATOMS = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text()
_JSON_VALUES = st.recursive(
    _JSON_ATOMS,
    lambda children: (
        st.lists(children, max_size=5) | st.dictionaries(st.text(max_size=12), children, max_size=5)
    ),
    max_leaves=20,
)


@given(payload=_JSON_VALUES)
def test_parse_search_response_never_raises(payload):
    result = openreview_parse.parse_search_response(payload)
    if result is not None:
        assert isinstance(result["total_results"], int)
        assert result["total_results"] >= 0
        assert isinstance(result["notes"], list)
        for note in result["notes"]:
            assert isinstance(note["openreview_id"], str) and note["openreview_id"]
            assert isinstance(note["authors"], list)
            assert isinstance(note["has_pdf"], bool)
            assert isinstance(note["is_dblp"], bool)


@given(raw=_JSON_VALUES)
def test_parse_note_never_raises(raw):
    result = openreview_parse.parse_note(raw)
    if result is not None:
        assert isinstance(result["openreview_id"], str) and result["openreview_id"]
        assert result["url"] == openreview_parse.FORUM_URL.format(result["openreview_id"])


@given(
    venue=st.none() | st.text(max_size=40),
    venueid=st.none() | st.text(max_size=40),
    ts=st.none() | st.integers() | st.text(max_size=20),
)
def test_extract_year_never_raises(venue, venueid, ts):
    year = openreview_parse.extract_year({"pdate": ts, "cdate": ts}, venue=venue, venueid=venueid)
    assert year is None or (1900 <= year <= 2100)


@given(raw=st.text(max_size=120))
def test_extract_openreview_id_never_raises_and_round_trips(raw):
    extracted = openreview_parse.extract_openreview_id(raw)
    assert openreview_parse.is_openreview_id(raw) is (extracted is not None)
    if extracted is not None:
        assert openreview_parse.extract_openreview_id(f"openreview:{extracted}") == extracted
        assert (
            openreview_parse.extract_openreview_id(f"https://openreview.net/forum?id={extracted}")
            == extracted
        )


@given(raw_notes=_JSON_VALUES)
def test_parse_forum_reviews_never_raises(raw_notes):
    result = openreview_parse.parse_forum_reviews(raw_notes, "forum12345")
    if result is not None:
        assert result["openreview_id"] == "forum12345"
        assert result["review_count"] == len(result["reviews"])
        assert result["rebuttal_count"] >= 0
        assert result["comment_count"] >= 0
