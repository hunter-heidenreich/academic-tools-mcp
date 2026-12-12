"""Shared Hypothesis strategies for property-based test suites."""

from __future__ import annotations

from typing import Any

from hypothesis import strategies as st


def json_values() -> st.SearchStrategy[Any]:
    """Arbitrary JSON values for upstream bodies no contract promises to type."""
    return st.recursive(
        st.none()
        | st.booleans()
        | st.integers()
        | st.floats(allow_nan=False, allow_infinity=False)
        | st.text(max_size=8),
        lambda children: (
            st.lists(children, max_size=3)
            | st.dictionaries(st.text(max_size=6), children, max_size=3)
        ),
        max_leaves=8,
    )


RESOLVER_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "https://www.doi.org/",
    "HTTPS://DOI.ORG/",
    "Https://Dx.Doi.Org/",
    "doi:",
    "DOI: ",
)

# Includes `#` and `?` — exactly what `quote(..., safe="/")` exists to neutralize.
PATH_HOSTILE_CHARS = st.characters(
    min_codepoint=33,
    max_codepoint=0x2FFF,
    blacklist_categories=("Cs", "Cc", "Zs", "Zl", "Zp"),
).filter(lambda c: not c.isspace())


def bare_dois() -> st.SearchStrategy[str]:
    """Syntactically valid DOIs whose suffixes may contain URL-hostile characters."""
    return st.builds(
        lambda registrant, suffix: f"10.{registrant}/{suffix}",
        st.integers(min_value=1000, max_value=99999999).map(str),
        st.text(alphabet=PATH_HOSTILE_CHARS, min_size=1, max_size=40),
    )
