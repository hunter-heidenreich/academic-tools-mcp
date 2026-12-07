"""Property-based tests for ``providers/crossref.py``."""

from __future__ import annotations

import asyncio
from urllib.parse import unquote, urlsplit

from hypothesis import HealthCheck, given, settings, strategies as st

from academic_tools_mcp.providers import crossref
from academic_tools_mcp.util import doinorm
from tests.helpers.json_transport import stub_json_responses


def _work_response(doi: str = "10.1234/x") -> dict:
    return {"message": {"DOI": doi, "title": ["A Great Work"], "type": "journal-article"}}


# Nested, so a wrong shape can hide under `message` or inside `items`.
_json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=8),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=12,
)

_search_bodies = st.one_of(
    _json_values,
    st.builds(lambda v: {"message": v}, _json_values),
    st.builds(lambda v: {"message": {"items": v}}, _json_values),
    st.builds(
        lambda i, t: {"message": {"items": i, "total-results": t}},
        st.lists(_json_values, max_size=4),
        _json_values,
    ),
)

# `#` and `?` are included, unlike `util/test_doinorm_properties.dois`: they are exactly
# what `quote(..., safe="/")` exists to neutralise.
_doi_suffix_chars = st.characters(
    min_codepoint=33,
    max_codepoint=0x2FFF,
    blacklist_categories=("Cs", "Cc", "Zs", "Zl", "Zp"),
).filter(lambda c: not c.isspace())

_bare_dois = st.builds(
    lambda registrant, suffix: f"10.{registrant}/{suffix}",
    st.integers(min_value=1000, max_value=99999999).map(str),
    st.text(alphabet=_doi_suffix_chars, min_size=1, max_size=40),
)


@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(body=_search_bodies)
def test_search_works_never_raises_and_always_returns_one_of_two_shapes(monkeypatch, body):
    """The tool layer indexes straight into these hits, so anything escaping
    here reaches the agent as a traceback rather than an ``{error}``."""
    stub_json_responses(monkeypatch, body, provider=crossref)
    crossref._search_gap.reset()
    crossref._throttle.reset()

    result = asyncio.run(crossref.search_works("some title"))

    assert isinstance(result, dict)
    if "error" in result:
        assert result["retryable"] is True
    else:
        assert isinstance(result["items"], list)
        assert all(isinstance(item, dict) for item in result["items"])
        assert "total_results" in result


@settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(doi=_bare_dois)
def test_the_requested_path_round_trips_to_the_bare_doi(monkeypatch, doi):
    """A surviving reserved character doesn't fail loudly — httpx fetches a
    different, existing record, which then caches under this DOI's key."""
    requests = stub_json_responses(monkeypatch, _work_response(doi), provider=crossref)
    crossref._throttle.reset()

    # force_refresh so every example fetches: hypothesis reuses one cache root,
    # and two DOIs differing only in case share a canonical key.
    result = asyncio.run(crossref.get_work(doi, force_refresh=True))

    if not requests:
        # `http.addresses_a_record` refused before the request was spent — an
        # encoded path that no longer names a record (a trailing `/` leaves the
        # /works *collection*). Nothing round-trips, and that is the outcome
        # this guard exists to produce. Mirrors the OpenCitations twin.
        assert result["not_found"] is True
        return

    path = urlsplit(str(requests[0].url)).path
    assert path.startswith("/v1/works/")
    tail = path.removeprefix("/v1/works/")
    assert "#" not in tail
    assert "?" not in tail
    assert unquote(tail) == doinorm.normalize(doi)
