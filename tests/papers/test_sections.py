"""Markdown structure: splitting into sections and reading one back.

Covers ``papers.sections`` — the pure half of the pipeline. No cache, no
subprocess: every test here is text in, dicts out.
"""

import pytest
from hypothesis import given, strategies as st

from academic_tools_mcp import papers
from academic_tools_mcp.papers import (
    find_in_markdown,
    first_section_heading,
    get_markdown_content,
    get_section_content,
    parse_sections,
    section_at_offset,
)
from academic_tools_mcp.papers.sections import parse_sections_and_detect, section_boundaries

_H2_MARKDOWN = """\
Some preamble text before any heading.

This has multiple lines.

## Introduction

This is the introduction section.

It has multiple paragraphs.

### Background

Some background information here.

### Motivation

Why we did this work.

## Related Work

Previous approaches to the problem.

## Methods

### Architecture

The model architecture is described here.

### Training

Training details go here with specifics.

More training details on a second paragraph.

## Results

We achieved state-of-the-art performance.

## Conclusion

In this paper, we presented our approach.
"""

_H1_MARKDOWN = """\
# Attention Is All You Need

Ashish Vaswani, Noam Shazeer

# Abstract

The dominant sequence transduction models are based on complex recurrent neural networks.

# 1 Introduction

Recurrent neural networks have been firmly established as state of the art.

Attention mechanisms have become an integral part of sequence modeling.

# 2 Background

The goal of reducing sequential computation forms the foundation of several approaches.

# 3 Model Architecture

Most competitive neural sequence transduction models have an encoder-decoder structure.

# 3.1 Encoder and Decoder Stacks

The encoder is composed of a stack of N=6 identical layers.

# 3.2 Attention

An attention function maps a query and key-value pairs to an output.

# 4 Why Self-Attention

In this section we compare various aspects of self-attention layers.

# 5 Training

We describe the training regime for our models.

# 5.1 Training Data and Batching

We trained on the WMT 2014 English-German dataset.

# 6 Results

Results on machine translation and other tasks.

# 7 Conclusion

In this work, we presented the Transformer.
"""

_NO_HEADINGS = """\
Just a document with no headings at all.

It has some content but no structure.
"""

_H2_ONLY_MARKDOWN = """\
## First Section

Content of first section.

## Second Section

Content of second section.
"""

_H2_WITH_MANY_H3S = """\
## Title
Preamble-ish.

## Results
### Sub A
text
### Sub B
text
### Sub C
text
### Sub D
text

## Methods
### Method A
text
### Method B
text
### Method C
text

## References
### Refs 1-10
text
### Refs 11-20
text
### Refs 21-30
text
"""


class TestParseSectionsH2:
    def test_captures_preamble(self):
        sections = parse_sections(_H2_MARKDOWN)
        assert sections[0]["title"] == "Preamble"
        assert sections[0]["index"] == 0

    def test_counts_all_sections(self):
        sections = parse_sections(_H2_MARKDOWN)
        # Preamble + Introduction + Related Work + Methods + Results + Conclusion
        assert len(sections) == 6

    def test_section_titles(self):
        sections = parse_sections(_H2_MARKDOWN)
        titles = [s["title"] for s in sections]
        assert titles == [
            "Preamble",
            "Introduction",
            "Related Work",
            "Methods",
            "Results",
            "Conclusion",
        ]

    def test_h3_previews(self):
        sections = parse_sections(_H2_MARKDOWN)
        intro = sections[1]
        assert intro["h3s"] == ["Background", "Motivation"]

    def test_methods_h3s(self):
        sections = parse_sections(_H2_MARKDOWN)
        methods = sections[3]
        assert methods["h3s"] == ["Architecture", "Training"]

    def test_section_with_no_h3s(self):
        sections = parse_sections(_H2_MARKDOWN)
        related = sections[2]
        assert related["h3s"] == []

    def test_approx_tokens_positive(self):
        sections = parse_sections(_H2_MARKDOWN)
        for section in sections:
            assert section["approx_tokens"] >= 1

    def test_indices_sequential(self):
        sections = parse_sections(_H2_MARKDOWN)
        for i, section in enumerate(sections):
            assert section["index"] == i

    def test_no_preamble_when_starts_with_h2(self):
        sections = parse_sections(_H2_ONLY_MARKDOWN)
        assert sections[0]["title"] == "First Section"
        assert len(sections) == 2

    def test_empty_input(self):
        sections = parse_sections("")
        assert sections == []


# ---------------------------------------------------------------------------
# parse_sections with H1-based documents (MinerU style)
# ---------------------------------------------------------------------------


class TestParseSectionsH1:
    def test_splits_on_h1(self):
        sections = parse_sections(_H1_MARKDOWN)
        titles = [s["title"] for s in sections]
        assert "1 Introduction" in titles
        assert "3 Model Architecture" in titles
        assert "7 Conclusion" in titles

    def test_title_is_preamble(self):
        """The paper title line becomes the first section (before 'Abstract')."""
        sections = parse_sections(_H1_MARKDOWN)
        assert sections[0]["title"] == "Attention Is All You Need"

    def test_subsections_as_previews(self):
        """H1 subsections (e.g. '# 3.1 ...') are NOT separate sections —
        they're not sub-level (H2). With all-H1 documents, there are no
        sub-headings to preview because everything is the same level."""
        # In the all-H1 document, subsections like "# 3.1" are the same level
        # as "# 3", so they become their own sections, not previews.
        sections = parse_sections(_H1_MARKDOWN)
        # "3 Model Architecture" should have no h3s since 3.1, 3.2 are also H1
        model_arch = [s for s in sections if "Model Architecture" in s["title"]]
        assert len(model_arch) == 1
        assert model_arch[0]["h3s"] == []

    def test_subsections_are_separate(self):
        """With all-H1, subsections like '3.1' and '3.2' are their own sections."""
        sections = parse_sections(_H1_MARKDOWN)
        titles = [s["title"] for s in sections]
        assert "3.1 Encoder and Decoder Stacks" in titles
        assert "3.2 Attention" in titles

    def test_section_count(self):
        sections = parse_sections(_H1_MARKDOWN)
        # Title + Abstract + 1 Intro + 2 Background + 3 Model + 3.1 + 3.2 +
        # 4 Self-Attn + 5 Training + 5.1 Data + 6 Results + 7 Conclusion = 12
        assert len(sections) == 12

    def test_no_headings_is_single_preamble(self):
        sections = parse_sections(_NO_HEADINGS)
        assert len(sections) == 1
        assert sections[0]["title"] == "Preamble"


class TestParseSectionsH3HeavyDocument:
    """Regression: a count-based heuristic flipped to H3-as-section once H3s
    outnumbered H2s, flattening the outline. Sections must follow the H1/H2
    boundaries regardless of how many H3s a section contains."""

    def test_section_titles(self):
        sections = parse_sections(_H2_WITH_MANY_H3S)
        assert [s["title"] for s in sections] == [
            "Title",
            "Results",
            "Methods",
            "References",
        ]

    def test_h3s_grouped_under_parent(self):
        sections = parse_sections(_H2_WITH_MANY_H3S)
        results = next(s for s in sections if s["title"] == "Results")
        assert results["h3s"] == ["Sub A", "Sub B", "Sub C", "Sub D"]
        refs = next(s for s in sections if s["title"] == "References")
        assert refs["h3s"] == ["Refs 1-10", "Refs 11-20", "Refs 21-30"]

    def test_h3s_never_promoted_to_sections(self):
        sections = parse_sections(_H2_WITH_MANY_H3S)
        titles = {s["title"] for s in sections}
        assert "Sub A" not in titles
        assert "Refs 1-10" not in titles


# ---------------------------------------------------------------------------
# get_section_content (works with both H1 and H2 documents)
# ---------------------------------------------------------------------------


class TestGetSectionContent:
    def test_get_by_index(self):
        result = get_section_content(_H2_MARKDOWN, 1)
        assert result["title"] == "Introduction"
        assert "introduction section" in result["content"]
        assert result["approx_tokens"] >= 1

    def test_get_by_title(self):
        result = get_section_content(_H2_MARKDOWN, "Methods")
        assert result["title"] == "Methods"
        assert "Architecture" in result["content"]

    def test_get_by_partial_title(self):
        result = get_section_content(_H2_MARKDOWN, "intro")
        assert result["title"] == "Introduction"

    def test_case_insensitive_title(self):
        result = get_section_content(_H2_MARKDOWN, "CONCLUSION")
        assert result["title"] == "Conclusion"

    def test_index_out_of_range(self):
        result = get_section_content(_H2_MARKDOWN, 99)
        assert "error" in result

    def test_no_title_match(self):
        result = get_section_content(_H2_MARKDOWN, "Nonexistent")
        assert "error" in result
        assert "Available" in result["error"]

    def test_ambiguous_title(self):
        # "Re" matches both "Related Work" and "Results"
        result = get_section_content(_H2_MARKDOWN, "Re")
        assert "error" in result
        assert "Ambiguous" in result["error"]

    def test_exact_title_wins_over_a_longer_one_containing_it(self):
        """Substring alone errors here, and the title came off the section index."""
        md = "## Introduction\n\nA.\n\n## Introduction and Related Work\n\nB.\n"
        result = get_section_content(md, "Introduction")
        assert result["title"] == "Introduction"
        assert result["content"] == "A."

    def test_exact_title_tier_is_case_insensitive(self):
        md = "## Results\n\nA.\n\n## Results and Discussion\n\nB.\n"
        assert get_section_content(md, "RESULTS")["title"] == "Results"

    def test_two_identical_titles_are_still_ambiguous(self):
        """The exact tier narrows; it does not invent a winner among equals."""
        md = "## Results\n\nA.\n\n## Methods\n\nB.\n\n## Results\n\nC.\n"
        assert "Ambiguous" in get_section_content(md, "Results")["error"]

    def test_a_short_query_no_longer_collides_with_the_preamble(self):
        """``Preamble`` contains an "a"; an appendix titled "A" must still resolve."""
        md = "lead-in text\n\n## A\n\nbody.\n"
        assert get_section_content(md, "A")["title"] == "A"

    def test_ascii_query_finds_accented_title(self):
        """An agent typing the ASCII spelling of an accented heading still
        lands on it — the exact pass misses, the diacritic-folded pass hits."""
        md = "## Résumé\n\nUn résumé.\n\n## Methods\n\nBody.\n"
        result = get_section_content(md, "Resume")
        assert result["title"] == "Résumé"

    def test_accented_query_finds_ascii_title(self):
        md = "## Resume\n\nA summary.\n\n## Methods\n\nBody.\n"
        result = get_section_content(md, "Résumé")
        assert result["title"] == "Resume"

    def test_exact_match_wins_over_folded(self):
        """Folding runs only when the exact pass finds nothing, so a paper
        carrying both spellings resolves instead of erroring as ambiguous."""
        md = "## Resume\n\nA.\n\n## Résumé\n\nB.\n"
        assert get_section_content(md, "Resume")["title"] == "Resume"
        assert get_section_content(md, "Résumé")["title"] == "Résumé"

    def test_folded_pass_can_still_be_ambiguous(self):
        md = "## Résumé\n\nA.\n\n## Resumé\n\nB.\n"
        result = get_section_content(md, "Resume")
        assert "Ambiguous" in result["error"]

    def test_folded_miss_still_lists_available_titles(self):
        md = "## Résumé\n\nA.\n"
        result = get_section_content(md, "Nonexistent")
        assert "Available" in result["error"]

    def test_preamble_by_index(self):
        result = get_section_content(_H2_MARKDOWN, 0)
        assert result["title"] == "Preamble"
        assert "preamble text" in result["content"]

    def test_section_includes_h3_content(self):
        result = get_section_content(_H2_MARKDOWN, "Methods")
        assert "### Architecture" in result["content"]
        assert "### Training" in result["content"]
        assert "Training details" in result["content"]

    def test_h1_document_get_by_title(self):
        result = get_section_content(_H1_MARKDOWN, "Introduction")
        assert result["title"] == "1 Introduction"
        assert "state of the art" in result["content"]

    def test_h1_document_get_by_index(self):
        result = get_section_content(_H1_MARKDOWN, 0)
        assert result["title"] == "Attention Is All You Need"

    def test_h2_only_get_by_index_zero(self):
        result = get_section_content(_H2_ONLY_MARKDOWN, 0)
        assert result["title"] == "First Section"

    # -- Pagination tests --

    def test_default_returns_full_section_in_one_slice(self):
        result = get_section_content(_H2_MARKDOWN, "Methods")
        assert result["offset"] == 0
        assert result["has_more"] is False
        assert result["next_offset"] is None
        assert result["chars_returned"] == result["total_chars"]
        assert "index" in result

    def test_small_max_chars_returns_first_slice(self):
        result = get_section_content(_H2_MARKDOWN, "Methods", max_chars=20)
        assert result["offset"] == 0
        assert result["chars_returned"] == 20
        assert len(result["content"]) == 20
        assert result["has_more"] is True
        assert result["next_offset"] == 20
        assert result["total_chars"] > 20

    def test_pagination_continuation_is_contiguous(self):
        first = get_section_content(_H2_MARKDOWN, "Methods", max_chars=20)
        second = get_section_content(
            _H2_MARKDOWN,
            "Methods",
            offset=first["next_offset"],
            max_chars=20,
        )
        assert second["offset"] == 20
        full = get_section_content(_H2_MARKDOWN, "Methods")
        assert full["content"].startswith(first["content"] + second["content"])

    def test_offset_at_total_chars_returns_empty_no_more(self):
        full = get_section_content(_H2_MARKDOWN, "Methods")
        end = get_section_content(
            _H2_MARKDOWN,
            "Methods",
            offset=full["total_chars"],
        )
        assert end["chars_returned"] == 0
        assert end["content"] == ""
        assert end["has_more"] is False
        assert end["next_offset"] is None

    def test_offset_beyond_section_errors(self):
        full = get_section_content(_H2_MARKDOWN, "Methods")
        result = get_section_content(
            _H2_MARKDOWN,
            "Methods",
            offset=full["total_chars"] + 100,
        )
        assert "error" in result

    def test_negative_offset_errors(self):
        result = get_section_content(_H2_MARKDOWN, "Methods", offset=-1)
        assert "error" in result

    def test_zero_or_negative_max_chars_errors(self):
        for bad in (0, -1):
            result = get_section_content(_H2_MARKDOWN, "Methods", max_chars=bad)
            assert "error" in result

    def test_approx_tokens_reflects_full_section_not_slice(self):
        full = get_section_content(_H2_MARKDOWN, "Methods")
        sliced = get_section_content(_H2_MARKDOWN, "Methods", max_chars=20)
        assert sliced["approx_tokens"] == full["approx_tokens"]
        assert sliced["total_chars"] == full["total_chars"]

    def test_resolved_index_returned_for_title_lookup(self):
        # _H2_MARKDOWN: Preamble, Introduction, Methods, ...
        result = get_section_content(_H2_MARKDOWN, "Methods")
        same_by_index = get_section_content(_H2_MARKDOWN, result["index"])
        assert result["title"] == same_by_index["title"]
        assert result["content"] == same_by_index["content"]


class TestApproxTokensAgreeAcrossTools:
    """``get_paper_sections`` and ``get_paper_section`` reported different
    ``approx_tokens`` for the same section.

    ``parse_sections`` measured the *unstripped* line join, so every estimate
    was inflated by the section's surrounding blank lines, and
    ``get_paper_sections``' ``total_approx_tokens`` summed the inflated
    variant. ``get_section_content`` measured the stripped text it actually
    returns. Existing tests only asserted the value was positive.
    """

    MARKDOWN = (
        "# Paper\n\n"
        "## Introduction\n\n\n\n"
        "Some introductory prose that runs on for a little while.\n\n\n\n"
        "## Methods\n\n"
        "We did the following things in a reasonably long paragraph.\n\n\n\n\n"
        "## Results\n\n"
        "It worked.\n\n\n"
    )

    def test_every_section_agrees(self):
        sections = papers.parse_sections(self.MARKDOWN)
        assert sections, "fixture produced no sections"
        for entry in sections:
            content = papers.get_section_content(self.MARKDOWN, entry["index"])
            assert entry["approx_tokens"] == content["approx_tokens"], (
                f"section {entry['index']} ({entry['title']!r}) disagrees"
            )

    def test_agrees_when_looked_up_by_title(self):
        sections = papers.parse_sections(self.MARKDOWN)
        for entry in sections:
            content = papers.get_section_content(self.MARKDOWN, entry["title"])
            assert entry["approx_tokens"] == content["approx_tokens"]

    def test_index_total_matches_the_sum_of_the_parts(self):
        sections = papers.parse_sections(self.MARKDOWN)
        index_total = sum(s["approx_tokens"] for s in sections)
        read_total = sum(
            papers.get_section_content(self.MARKDOWN, s["index"])["approx_tokens"] for s in sections
        )
        assert index_total == read_total

    def test_trailing_blank_lines_do_not_inflate_the_estimate(self):
        lean = "## A\n\nbody text here\n"
        padded = "## A\n\nbody text here\n\n\n\n\n\n\n\n\n\n"
        assert (
            papers.parse_sections(lean)[0]["approx_tokens"]
            == papers.parse_sections(padded)[0]["approx_tokens"]
        )


class TestFirstSectionHeading:
    """The single home for 'which heading levels are title-level', so the
    corpus index and the section index cannot disagree.
    """

    def test_finds_an_h1(self):
        assert papers.first_section_heading("# Attention\n\nbody\n") == "Attention"

    def test_finds_an_h2(self):
        assert papers.first_section_heading("## Attention\n\nbody\n") == "Attention"

    def test_skips_preamble_prose(self):
        assert papers.first_section_heading("some prose\n\n## Real\n\nb\n") == "Real"

    def test_an_h3_is_not_title_level(self):
        assert papers.first_section_heading("### Sub\n\nbody\n") is None

    def test_a_headingless_document_has_none(self):
        assert papers.first_section_heading("just prose\n") is None

    def test_the_first_of_several_wins(self):
        assert papers.first_section_heading("# A\n\nx\n\n# B\n\ny\n") == "A"

    def test_bare_hashes_without_inline_whitespace_do_not_capture_next_line(self):
        assert papers.first_section_heading("##\nNot a heading\n# Real Title\n") == "Real Title"


class TestSectionAtOffsetPastTheLastSection:
    def test_an_offset_in_a_trailing_empty_section_resolves_to_the_last_real_one(self):
        # "# B" opens a section with no body, so it is filtered out and the
        # offset lands past every surviving span.
        markdown = "# A\n\nbody\n\n# B\n\n\n"
        offset = markdown.index("# B")
        assert papers.section_at_offset(markdown, offset) == (0, "A")

    def test_an_offset_past_the_end_of_the_document_still_resolves(self):
        markdown = "# A\n\nbody\n\n# B\n\n\n"
        index, title = papers.section_at_offset(markdown, len(markdown) * 10)
        assert (index, title) == (0, "A")
        assert "error" not in papers.get_section_content(markdown, index)


class TestSectionIndexBounds:
    """Python's negative indexing makes the lower half of the range guard
    load-bearing: without it ``spans[-1]`` reads the *last* section instead of
    erroring, and an agent paging backwards is silently served the wrong text.
    """

    @pytest.mark.parametrize("index", [-1, -2, -100])
    def test_a_negative_index_is_out_of_range(self, index):
        result = get_section_content(_H2_MARKDOWN, index)
        assert "out of range" in result["error"]
        assert "content" not in result

    def test_the_first_index_past_the_end_is_out_of_range(self):
        count = len(section_boundaries(_H2_MARKDOWN))
        assert "out of range" in get_section_content(_H2_MARKDOWN, count)["error"]

    def test_the_last_valid_index_still_reads(self):
        count = len(section_boundaries(_H2_MARKDOWN))
        assert "error" not in get_section_content(_H2_MARKDOWN, count - 1)


class TestDeepHeadingsAreIgnored:
    """H4+ open nothing and are collected nowhere — stated in the module
    docstring and in the rules, and previously asserted by nothing: adding 4 to
    the section levels passed the whole suite.
    """

    _DOC = "## Real\n\nbody one\n\n#### Deep\n\nbody two\n\n### Sub\n\nbody three\n"

    def test_an_h4_does_not_open_a_section(self):
        assert [sp.title for sp in section_boundaries(self._DOC)] == ["Real"]

    def test_an_h4_is_not_collected_as_a_subheading(self):
        assert parse_sections(self._DOC)[0]["h3s"] == ["Sub"]

    def test_an_h4_is_not_title_level(self):
        assert first_section_heading("#### Deep\n\nbody\n") is None

    def test_an_h4_only_document_detects_no_sections(self):
        _, detected = parse_sections_and_detect("#### Deep\n\nbody\n")
        assert detected is False


class TestOffsetOnASurvivingHeading:
    def test_a_heading_resolves_forward_to_the_section_it_opens(self):
        """Documented in ``section_at_offset``'s comment and pinned nowhere:
        resolving backwards to the *previous* section kept every test green.
        """
        md = "## Intro\n\nfirst\n\n## Methods\n\nsecond chunk here\n"
        assert section_at_offset(md, md.index("## Methods")) == (1, "Methods")
        # And the byte before it still belongs to the previous section.
        assert section_at_offset(md, md.index("first")) == (0, "Intro")


_heading_title = (
    st.text(
        alphabet=st.characters(
            whitelist_categories=("L", "N", "P", "S"),
            blacklist_characters="#\r\n",
        ),
        min_size=1,
        max_size=25,
    )
    .map(str.strip)
    .filter(bool)
)

_body_line = (
    st.text(
        alphabet=st.characters(
            blacklist_categories=("Cs", "Cc"),
            blacklist_characters="#",
        ),
        min_size=1,
        max_size=40,
    )
    .map(str.strip)
    .filter(bool)
)

_section_pair = st.tuples(_heading_title, st.lists(_body_line, min_size=1, max_size=4))


class TestSectionProperties:
    @given(
        preamble=st.lists(_body_line, max_size=2),
        sec_list=st.lists(_section_pair, min_size=1, max_size=5),
    )
    def test_parse_and_get_section_content_agree_on_every_section(
        self, preamble: list[str], sec_list: list[tuple[str, list[str]]]
    ) -> None:
        parts: list[str] = []
        if preamble:
            parts.append("\n".join(preamble))
        for title, lines in sec_list:
            parts.append(f"## {title}\n\n" + "\n".join(lines))
        md = "\n\n".join(parts)
        parsed, detected = parse_sections_and_detect(md)
        assert detected is True
        assert len(parsed) == len(sec_list) + (1 if preamble else 0)
        for idx, entry in enumerate(parsed):
            assert entry["index"] == idx
            content = get_section_content(md, idx)
            assert "error" not in content
            assert content["title"] == entry["title"]
            assert content["approx_tokens"] == entry["approx_tokens"]
            assert content["total_chars"] == len(content["content"])

    @given(
        prefix=_body_line,
        needle=st.sampled_from(["attention", "ﬁlter", "café", "İstanbul", "straße", "α-helix"]),
        suffix=_body_line,
        normalize=st.booleans(),
    )
    def test_find_in_markdown_char_offset_slices_section_content_to_exact_match(
        self, prefix: str, needle: str, suffix: str, normalize: bool
    ) -> None:
        md = f"## Intro\n\n{prefix} {needle} {suffix}\n"
        hits, truncated = find_in_markdown(md, needle, normalize=normalize)
        assert truncated is False
        assert len(hits) >= 1
        for hit in hits:
            sec = get_section_content(md, hit["section_index"])
            start = hit["char_offset"]
            end = start + len(hit["match"])
            assert sec["content"][start:end] == hit["match"]


class TestGetMarkdownContent:
    """``get_markdown_content`` slices the full document under the same contract
    as ``get_section_content``: stripped outer whitespace, empty-document detection
    via ``_scan``, and ``offset`` / ``max_chars`` pagination.
    """

    def test_reads_full_document_in_one_slice(self):
        result = get_markdown_content(_H2_MARKDOWN)
        expected = _H2_MARKDOWN.strip()
        assert result == {
            "content": expected,
            "offset": 0,
            "chars_returned": len(expected),
            "total_chars": len(expected),
            "approx_tokens": max(1, len(expected) // 4),
            "has_more": False,
            "next_offset": None,
        }

    def test_paginates_across_slices_with_next_offset(self):
        expected = _H2_MARKDOWN.strip()
        first = get_markdown_content(_H2_MARKDOWN, offset=0, max_chars=50)
        assert first["chars_returned"] == 50
        assert first["total_chars"] == len(expected)
        assert first["has_more"] is True
        assert first["next_offset"] == 50

        rest = get_markdown_content(_H2_MARKDOWN, offset=first["next_offset"], max_chars=10000)
        assert first["content"] + rest["content"] == expected
        assert rest["has_more"] is False
        assert rest["next_offset"] is None

    def test_offset_at_total_chars_returns_empty_slice(self):
        expected = _H2_MARKDOWN.strip()
        result = get_markdown_content(_H2_MARKDOWN, offset=len(expected))
        assert result["content"] == ""
        assert result["chars_returned"] == 0
        assert result["has_more"] is False
        assert result["next_offset"] is None

    def test_offset_beyond_total_chars_returns_error(self):
        expected = _H2_MARKDOWN.strip()
        result = get_markdown_content(_H2_MARKDOWN, offset=len(expected) + 1)
        assert "beyond document length" in result["error"]

    @pytest.mark.parametrize("max_chars", [0, -1, -50])
    def test_non_positive_max_chars_rejected(self, max_chars):
        result = get_markdown_content(_H2_MARKDOWN, max_chars=max_chars)
        assert "max_chars must be positive" in result["error"]

    @pytest.mark.parametrize("offset", [-1, -10])
    def test_negative_offset_rejected(self, offset):
        result = get_markdown_content(_H2_MARKDOWN, offset=offset)
        assert "offset must be non-negative" in result["error"]

    @pytest.mark.parametrize("empty", ["", "   \n\n  ", "# Title only\n\n## Empty heading\n"])
    def test_empty_or_heading_only_markdown_returns_empty_error(self, empty):
        result = get_markdown_content(empty)
        assert "empty" in result["error"].lower()
        assert result["retryable"] is False
        assert "suggestion" in result


class TestEmptyConversion:
    """A converter can exit 0 having produced an empty markdown file (a
    0-page PDF, an image-only scan). Reading a section then produced the
    literal, useless ``out of range (0--1)``.
    """

    @pytest.mark.parametrize("markdown", ["", "   ", "\n\n\n", "\t \n  \n"])
    @pytest.mark.parametrize("section", [0, "Introduction"])
    def test_says_what_actually_happened(self, markdown, section):
        result = papers.get_section_content(markdown, section)

        assert "empty" in result["error"].lower()
        assert "0--1" not in result["error"]
        assert "suggestion" in result
        assert result["retryable"] is False

    def test_suggestion_names_the_likely_cause(self):
        result = papers.get_section_content("", 0)
        assert "text layer" in result["suggestion"]
        assert "convert_paper" in result["suggestion"]

    def test_a_real_document_still_range_checks_normally(self):
        result = papers.get_section_content("## A\n\nbody\n", 9)
        assert "out of range (0-0)" in result["error"]

    def test_a_real_document_still_reports_a_missing_title(self):
        result = papers.get_section_content("## A\n\nbody\n", "Nonexistent")
        assert "No section matching" in result["error"]


# ---------------------------------------------------------------------------
# papers.find_in_markdown
# ---------------------------------------------------------------------------


_FIND_DOC = """\
## Introduction

We use a transformer architecture for token prediction.

## Methods

### Architecture

The transformer has multi-head attention.

### Training

Training uses transformer-friendly batching and self-attention.

## Results

The transformer outperforms baselines on every set.
"""


class TestFindInMarkdown:
    def test_returns_hits_with_section_and_offset(self):
        hits, truncated = papers.find_in_markdown(_FIND_DOC, "transformer")
        assert len(hits) >= 4
        assert truncated is False
        assert all("section" in h for h in hits)
        assert all("char_offset" in h for h in hits)
        assert all("snippet" in h for h in hits)
        assert all(h["match"] == "transformer" for h in hits)
        assert hits[0]["section"] == "Introduction"

    def test_case_insensitive_default(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "TRANSFORMER")
        assert len(hits) >= 4
        assert hits[0]["match"] == "transformer"

    def test_case_sensitive_filters(self):
        hits, truncated = papers.find_in_markdown(_FIND_DOC, "TRANSFORMER", case_sensitive=True)
        assert hits == []
        assert truncated is False

    def test_whole_words_excludes_partial(self):
        all_hits, _ = papers.find_in_markdown(_FIND_DOC, "use")
        whole, _ = papers.find_in_markdown(_FIND_DOC, "use", whole_words=True)
        assert len(all_hits) > len(whole) >= 1
        for h in whole:
            assert h["match"] == "use"

    def test_max_results_caps_output_and_flags_truncated(self):
        hits, truncated = papers.find_in_markdown(_FIND_DOC, "transformer", max_results=2)
        assert len(hits) == 2
        assert truncated is True

    def test_not_truncated_when_under_cap(self):
        hits, truncated = papers.find_in_markdown(_FIND_DOC, "multi-head attention", max_results=20)
        assert len(hits) == 1
        assert truncated is False

    def test_not_truncated_when_matches_equal_cap(self):
        all_hits, _ = papers.find_in_markdown(_FIND_DOC, "transformer")
        exact = len(all_hits)
        hits, truncated = papers.find_in_markdown(_FIND_DOC, "transformer", max_results=exact)
        assert len(hits) == exact
        assert truncated is False

    def test_offsets_align_with_get_section_content(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "multi-head attention")
        assert len(hits) == 1
        h = hits[0]
        section = papers.get_section_content(_FIND_DOC, h["section_index"])
        assert (
            section["content"][h["char_offset"] : h["char_offset"] + len("multi-head attention")]
            == "multi-head attention"
        )

    def test_no_match_returns_empty(self):
        assert papers.find_in_markdown(_FIND_DOC, "quantum entanglement") == ([], False)

    def test_empty_query_returns_empty(self):
        assert papers.find_in_markdown(_FIND_DOC, "") == ([], False)


_FIND_DOC_ACCENTS = """\
## References

Work by Gutiérrez on the café method (a naïve baseline).

## Notes

The ﬁnal café result is reported here.
"""


class TestFindInMarkdownNormalize:
    def test_default_does_not_fold(self):
        hits, truncated = papers.find_in_markdown(_FIND_DOC_ACCENTS, "cafe")
        assert hits == []
        assert truncated is False

    def test_unaccented_query_matches_accented_text(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC_ACCENTS, "cafe", normalize=True)
        assert len(hits) >= 1
        assert hits[0]["match"] == "café"

    def test_accented_query_matches_unaccented_query_direction(self):
        doc = "## S\n\nThe cafe is open.\n"
        hits, _ = papers.find_in_markdown(doc, "café", normalize=True)
        assert len(hits) == 1
        assert hits[0]["match"] == "cafe"

    def test_offsets_align_with_get_section_content(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC_ACCENTS, "Gutierrez", normalize=True)
        assert len(hits) == 1
        h = hits[0]
        section = papers.get_section_content(_FIND_DOC_ACCENTS, h["section_index"])
        off = h["char_offset"]
        assert section["content"][off : off + len(h["match"])] == h["match"]
        assert h["match"] == "Gutiérrez"

    def test_ligature_folds(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC_ACCENTS, "final", normalize=True)
        assert len(hits) == 1
        assert hits[0]["match"] == "ﬁnal"

    def test_whole_words_with_normalize(self):
        doc = "## S\n\nThe café and the cafeteria differ.\n"
        hits, _ = papers.find_in_markdown(doc, "cafe", normalize=True, whole_words=True)
        assert len(hits) == 1
        assert hits[0]["match"] == "café"

    def test_all_combining_query_returns_empty(self):
        assert papers.find_in_markdown(_FIND_DOC_ACCENTS, "́", normalize=True) == ([], False)


class TestFindInMarkdownSnippets:
    """The snippet is agent-facing output and was asserted nowhere: every test
    checked only that the key existed, so an empty or newline-riddled snippet
    shipped green.
    """

    def test_a_snippet_contains_the_match_and_its_context(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "multi-head")
        snippet = hits[0]["snippet"]
        assert "multi-head" in snippet
        assert "The transformer has" in snippet, "the left window was not included"

    def test_a_snippet_is_one_line(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "Architecture")
        assert hits, "expected a match spanning the heading/body boundary"
        assert all("\n" not in h["snippet"] for h in hits)

    def test_a_match_at_the_start_clamps_the_left_window(self):
        hits, _ = papers.find_in_markdown("## S\n\nalpha beta gamma\n", "alpha")
        assert hits[0]["char_offset"] == 0
        assert hits[0]["snippet"].startswith("alpha")

    def test_a_match_at_the_end_clamps_the_right_window(self):
        hits, _ = papers.find_in_markdown("## S\n\nalpha beta omega\n", "omega")
        assert hits[0]["snippet"].endswith("omega")

    def test_case_sensitive_still_finds_a_correctly_cased_match(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "transformer", case_sensitive=True)
        assert len(hits) == 4

    def test_every_hit_names_its_own_section(self):
        hits, _ = papers.find_in_markdown(_FIND_DOC, "transformer")
        assert [h["section"] for h in hits] == ["Introduction", "Methods", "Methods", "Results"]
        assert [h["section_index"] for h in hits] == [0, 1, 1, 2]

    def test_a_document_with_no_sections_finds_nothing(self):
        assert papers.find_in_markdown("", "anything") == ([], False)

    @pytest.mark.parametrize(
        ("markdown", "expected"),
        [
            ("## A\n\nbody\n", True),
            ("# A\n\nbody\n", True),
            # H3 alone does not open a section, so it is not detection.
            ("### Sub\n\nbody\n", False),
            ("plain text only\n", False),
        ],
    )
    def test_parse_sections_and_detect_heading_levels(self, markdown, expected):
        assert parse_sections_and_detect(markdown)[1] is expected
