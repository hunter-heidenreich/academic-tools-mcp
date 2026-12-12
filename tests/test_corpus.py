"""Tests for the BM25 search over cached markdown files."""

import os
import sqlite3
from pathlib import Path

import pytest

from academic_tools_mcp import corpus, papers, routing
from academic_tools_mcp.store import cache, stems
from academic_tools_mcp.tools import search
from tests.helpers.conversion_fakes import seed_markdown

# ---------------------------------------------------------------------------
# Tokenisation
# ---------------------------------------------------------------------------


class TestContentTokens:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # "is" and "you" are stopwords; "all" is deliberately NOT a stopword.
            ("Attention Is All You Need", {"attention", "all", "need"}),
            # Brackets, parens, commas, trailing period on "al." stripped cleanly.
            ("Vaswani et al. (2017), [1]", {"vaswani", "et", "al", "2017"}),
            # Intra-word hyphens survive as single tokens.
            ("self-attention and cross-attention", {"self-attention", "cross-attention"}),
            # Version strings and acronyms with dots stay intact.
            ("BM25 ranks model v1.5 fine-tuned", {"bm25", "ranks", "model", "v1.5", "fine-tuned"}),
            # Classic stopwords are dropped while content words survive.
            (
                "the model is trained on a corpus of papers",
                {"model", "trained", "corpus", "papers"},
            ),
            # Single-char tokens ("x", "y") dropped; "x86" kept.
            ("we run x and y on x86 hardware", {"run", "x86", "hardware"}),
        ],
        ids=["case-and-stops", "punctuation", "hyphens", "dots", "stopwords", "single-char"],
    )
    def test_tokenizes_expected_terms(self, text, expected):
        assert corpus._content_tokens(text) == expected

    def test_normalize_folds_diacritics(self):
        # Without normalize the diacritic splits the token (the regex
        # only keeps [a-z0-9-.] runs), so "Gutiérrez" → ["guti", "rrez"].
        assert corpus._content_tokens("Gutiérrez") == {"guti", "rrez"}
        # With normalize it folds to a single ASCII token.
        assert corpus._content_tokens("Gutiérrez", normalize=True) == {"gutierrez"}


# ---------------------------------------------------------------------------
# Section attribution
# ---------------------------------------------------------------------------


class TestSectionForOffset:
    """Returns ``(section_index, title)`` — the index is the chainable handle.

    It used to return only a title, which ``get_paper_section`` rejects with
    "Ambiguous section title" whenever a paper repeats a heading (10.9% of a
    real corpus), and it was computed by a separate dialect that lacked the
    empty-section filter, so it could name a section the reader's index had
    already dropped.
    """

    @pytest.mark.parametrize(
        ("md", "target", "expected"),
        [
            (
                "## Intro\n\nfirst\n\n## Methods\n\nsecond chunk here\n",
                "second chunk",
                (1, "Methods"),
            ),
            ("## Methods\n\n### Setup\n\ndetails go here\n", "details", (0, "Methods")),
            ("# A\n\nbody\n", -1, None),
            ("", 0, None),
            ("Preface text\n\n## First\n\nbody\n", 0, (0, "Preamble")),
        ],
        ids=["enclosing-h2", "h3-stays-in-h2", "negative-offset", "empty-doc", "preamble"],
    )
    def test_resolves_offset(self, md, target, expected):
        offset = md.index(target) if isinstance(target, str) else target
        assert papers.section_at_offset(md, offset) == expected

    def test_index_is_accepted_by_get_section_content(self):
        # The whole point: whatever index comes back must be chainable.
        md = "## Intro\n\nfirst\n\n## Methods\n\nsecond chunk here\n"
        index, title = papers.section_at_offset(md, md.index("second chunk"))
        got = papers.get_section_content(md, index)
        assert "error" not in got
        assert got["title"] == title

    def test_repeated_titles_still_resolve_to_distinct_indices(self):
        # The failure mode this exists to fix: two sections named "Results".
        md = "## Results\n\nalpha here\n\n## Methods\n\nmid\n\n## Results\n\nbeta here\n"
        first = papers.section_at_offset(md, md.index("alpha"))
        second = papers.section_at_offset(md, md.index("beta"))
        assert first[1] == second[1] == "Results"
        assert first[0] != second[0]
        # Chaining by title is what used to fail.
        assert "error" in papers.get_section_content(md, "Results")
        for index, _title in (first, second):
            assert "error" not in papers.get_section_content(md, index)

    def test_empty_sections_are_skipped_consistently(self):
        # A heading with no body is dropped from the reader's index, so it
        # must not be nameable here either.
        md = "## Empty\n\n## Real\n\nactual body text\n"
        index, title = papers.section_at_offset(md, md.index("actual"))
        assert title == "Real"
        assert papers.get_section_content(md, index)["title"] == "Real"


# ---------------------------------------------------------------------------
# Snippet extraction
# ---------------------------------------------------------------------------


class TestExtractSnippet:
    def test_centers_on_query_term(self):
        body = "lorem ipsum " * 50 + "variational dropout " + "lorem " * 50
        snippet, offset = corpus._extract_snippet(body, {"variational", "dropout"})
        assert "variational dropout" in snippet
        assert offset is not None

    def test_prefers_cooccurring_terms(self):
        body = (
            "padding " * 100
            + "dropout regularisation works "
            + "padding " * 200
            + "variational dropout helps inference "
            + "padding " * 100
        )
        snippet, _ = corpus._extract_snippet(body, {"variational", "dropout"})
        assert "variational dropout" in snippet

    def test_no_terms_reports_no_offset(self):
        # Unreachable from `search` (an empty MATCH short-circuits first), but
        # it is the same "nothing to centre on" case as a term that misses, and
        # must answer the same way — an offset of 0 would let the caller
        # attribute whichever section happens to start the document.
        snippet, offset = corpus._extract_snippet("# Title\n\nBody text.", set())
        assert offset is None
        assert snippet.startswith("# Title")

    def test_a_repeated_term_leaves_the_sliding_window_correctly(self):
        # The window slides over the hits keeping a per-term count; a term
        # repeated inside one window must be decremented, not dropped, or the
        # window forgets it is still present and mis-scores the next position.
        gap = "..." * 200
        markdown = (
            "alpha alpha alpha " * 5 + gap + " delta " + gap + " alpha alpha beta gamma " + gap
        )
        snippet, offset = corpus._extract_snippet(markdown, {"alpha", "beta", "gamma", "delta"})
        assert offset is not None
        assert "beta" in snippet and "gamma" in snippet

    def test_a_term_that_prefixes_another_is_not_swallowed_by_it(self):
        """The alternation is ordered longest-first, and that is load-bearing.

        Word boundaries settle "attention" against "attentions" on their own.
        They do not settle a pair that splits on the hyphen or dot
        ``_content_tokens`` deliberately keeps: shortest-first, "self" matches
        inside "self-attention" because the hyphen is a real boundary, and both
        hits are recorded under the same term. The passage then counts one
        distinct term where it holds two, and loses to a later cluster.
        """
        gap = "filler word here. " * 20  # wider than the window
        body = "self self-attention " + gap + "gamma delta " + gap
        terms = {"self", "self-attention", "gamma", "delta"}

        _, offset = corpus._extract_snippet(body, terms)

        assert body[offset:].startswith("self self-attention")

    def test_falls_back_to_head_when_no_match(self):
        body = "introduction " * 50
        snippet, offset = corpus._extract_snippet(body, {"missing"})
        assert offset is None
        assert "introduction" in snippet

    def test_word_boundary_match(self):
        # "drop" must NOT match inside "dropout".
        body = "we use dropout heavily in training"
        _, offset = corpus._extract_snippet(body, {"drop"})
        assert offset is None

    def test_normalize_locates_accented_term_at_original_offset(self):
        body = "padding " * 20 + "Work by Gutiérrez here " + "padding " * 20
        _, offset = corpus._extract_snippet(body, {"gutierrez"}, normalize=True)
        assert offset is not None
        assert body[offset : offset + len("Gutiérrez")] == "Gutiérrez"


# ---------------------------------------------------------------------------
# Filename → canonical inversion
# ---------------------------------------------------------------------------


class TestFilenameToCanonical:
    @pytest.mark.parametrize(
        ("namespace", "stem", "expected"),
        [
            ("arxiv", "2301.00001", "2301.00001"),
            ("arxiv", "hep-th_9901001", "hep-th/9901001"),
            ("arxiv", "hep-th_9901001v2", "hep-th/9901001v2"),
            ("arxiv", "cs_0501001", "cs/0501001"),
            ("arxiv", "math_0309136", "math/0309136"),
            ("arxiv", "math.gt_0309136", "math.gt/0309136"),
            ("biorxiv", "10.1101_2024.01.01.123", "10.1101/2024.01.01.123"),
            ("biorxiv", "weird_stem", "weird_stem"),
            ("acl_anthology", "2023.acl-long.1", "2023.acl-long.1"),
            ("acl_anthology", "P16-1160", "P16-1160"),
            ("manual", "my-imported-paper", "my-imported-paper"),
            ("manual", "10.1038_s41586-021-03819-2", "10.1038/s41586-021-03819-2"),
            ("manual", "10.1234_a_b", "10.1234/a_b"),
            ("manual", stems.safe_stem("10.1002/(sici)1097-0258"), "10.1002/(sici)1097-0258"),
            ("manual", stems.safe_stem("10.1234/a%2fb"), "10.1234/a%2fb"),
            ("openalex", "10.1234_x", "10.1234_x"),
        ],
    )
    def test_inverts_or_passes_through_stem(self, namespace, stem, expected):
        assert corpus._filename_to_canonical(namespace, stem) == expected

    @pytest.mark.parametrize(
        "identifier",
        [
            "hep-th/9901001",
            "hep-th/9901001v2",
            "HEP-TH/9901001",
            "math.GT/0309136",
            "cond-mat.stat-mech/0501001",
            "2301.00001",
            "2301.00001v2",
            "10.1101/2024.01.01.123",
            "10.18653/v1/2023.acl-long.1",
            "https://aclanthology.org/W04-1013/",
            "10.1038/s41586-021-03819-2",
            "my-imported-paper",
        ],
    )
    def test_round_trips_through_the_namespace_the_router_assigns(self, identifier):
        """The composed contract: a hit's canonical_id chains back into the tools.

        The namespace comes from ``resolve_target``, not from the test — a
        shape asserted against a namespace the router never assigns is a green
        test over a dead branch.
        """
        target = routing.resolve_target(identifier)
        stem = stems.safe_stem(target["canonical"])
        assert corpus._filename_to_canonical(target["namespace"], stem) == (target["canonical"])


# ---------------------------------------------------------------------------
# End-to-end search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_empty_cache_returns_empty(self):
        assert corpus.search("anything") == []

    def test_no_match_returns_empty(self):
        seed_markdown(
            "arxiv",
            "2301.00001",
            "# Paper\n\n## Abstract\n\nThis is about cats and dogs.\n",
        )
        assert corpus.search("variational dropout") == []

    def test_ranks_relevant_doc_first(self):
        seed_markdown(
            "arxiv",
            "1706.03762",
            "# Attention Is All You Need\n\n"
            "## Abstract\n\n"
            "We propose the Transformer, a model based solely on attention "
            "mechanisms. Attention attention attention transformer.\n",
        )
        seed_markdown(
            "arxiv",
            "1409.0473",
            "# Translation by Aligning\n\n"
            "## Abstract\n\n"
            "We propose a sequence-to-sequence model.\n",
        )
        hits = corpus.search("attention transformer")
        assert len(hits) >= 1
        assert hits[0]["canonical_id"] == "1706.03762"
        assert hits[0]["title"] == "Attention Is All You Need"

    def test_normalize_retrieves_accented_doc(self):
        seed_markdown(
            "arxiv",
            "2301.00002",
            "# Survey\n\n## Refs\n\nMethod introduced by Gutiérrez et al.\n",
        )
        assert corpus.search("gutierrez") == []
        hits = corpus.search("gutierrez", normalize=True)
        assert len(hits) == 1
        assert hits[0]["canonical_id"] == "2301.00002"
        assert hits[0]["score"] > 0

    def test_response_shape(self):
        body = (
            "# Some Paper\n\n"
            "## Introduction\n\nbackground prose here.\n\n"
            "## Methods\n\n" + "The transformer applies attention everywhere. " * 5 + "\n"
        )
        seed_markdown("arxiv", "1706.03762", body)
        hits = corpus.search("transformer attention")
        assert len(hits) == 1
        h = hits[0]
        assert set(h.keys()) == {
            "namespace",
            "canonical_id",
            "score",
            "title",
            "snippet",
            "section",
            "section_index",
            "char_offset",
            "char_count",
        }
        assert h["namespace"] == "arxiv"
        assert h["canonical_id"] == "1706.03762"
        assert h["score"] > 0
        assert h["section"] == "Methods"
        assert h["char_count"] > 0

    def test_top_k_caps_results(self):
        for i in range(5):
            seed_markdown(
                "arxiv",
                f"230{i}.00001",
                f"# Paper {i}\n\n## Abstract\n\nattention is the topic.\n",
            )
        hits = corpus.search("attention", top_k=2)
        assert len(hits) == 2

    def test_namespace_filter(self):
        seed_markdown("arxiv", "2301.00001", "# Arxiv paper\n\nattention mechanism here.\n")
        seed_markdown("manual", "my-paper", "# Manual paper\n\nattention mechanism here.\n")
        hits = corpus.search("attention", namespace="manual")
        assert len(hits) == 1
        assert hits[0]["namespace"] == "manual"
        assert hits[0]["canonical_id"] == "my-paper"

    def test_acl_canonical_id_restored_in_results(self):
        seed_markdown("acl_anthology", "2023.acl-long.1", "# Some ACL paper\n\nattention.\n")
        hits = corpus.search("attention")
        assert hits[0]["canonical_id"] == "2023.acl-long.1"

    def test_zero_score_hits_dropped(self):
        seed_markdown("arxiv", "2301.99999", "")
        seed_markdown("arxiv", "1706.03762", "# Real paper\n\nattention everywhere.\n")
        hits = corpus.search("attention")
        assert all(h["score"] > 0 for h in hits)
        assert all(h["canonical_id"] != "2301.99999" for h in hits)

    @pytest.mark.parametrize("top_k", [0, -5])
    def test_non_positive_top_k_returns_empty(self, top_k):
        seed_markdown("arxiv", "2301.00001", "# x\n\nattention.\n")
        assert corpus.search("attention", top_k=top_k) == []

    def test_tie_break_is_deterministic_by_stem(self):
        # Identical content → identical BM25 score. Seed b, c first, then
        # append a last — output must still sort by (namespace, stem).
        content = "# Doc\n\n## Abstract\n\nattention transformer model.\n"
        seed_markdown("arxiv", "b", content)
        seed_markdown("arxiv", "c", content)
        corpus.search("attention")  # builds index with entries [b, c]
        seed_markdown("arxiv", "a", content)  # appended at end
        hits = corpus.search("attention")
        assert [h["canonical_id"] for h in hits] == ["a", "b", "c"]

    def test_a_hit_the_snippet_scan_cannot_locate_reports_no_section(self):
        """FTS5 and the snippet scan disagree about "_", and the hit says so.

        ``unicode61`` treats "_" as a separator, so "attention_model" indexes
        as two tokens and the query matches — but Python's word boundary counts
        "_" as a word character, so the boundary scan finds nothing. The hit is
        real; it just comes back uncentred, and must report that honestly
        rather than naming whichever section happens to hold offset 0.
        """
        seed_markdown("arxiv", "p", "# T\n\n## Body\n\nthe attention_model was used.\n")

        (hit,) = corpus.search("attention")

        assert hit["char_offset"] is None
        assert hit["section"] is None
        assert hit["section_index"] is None
        assert hit["score"] > 0

    @staticmethod
    def _break_reads_of(monkeypatch, filename):
        """Make ``read_text`` raise for one markdown file, leaving others alone."""
        original_read = Path.read_text

        def selective_read(self, *args, **kwargs):
            if self.name == filename:
                raise OSError("vanished")
            return original_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", selective_read)

    def test_unreadable_file_does_not_fail_the_refresh(self, monkeypatch):
        # A file that cannot be read at index time is flagged, not fatal.
        seed_markdown("arxiv", "2301.00001", "# Real\n\nattention here.\n")
        seed_markdown("arxiv", "ghost", "attention too\n")

        self._break_reads_of(monkeypatch, "ghost.md")
        hits = corpus.search("attention")

        assert [h["canonical_id"] for h in hits] == ["2301.00001"]

    def test_a_winner_that_vanishes_before_the_snippet_read_is_skipped(self, monkeypatch):
        """A concurrent eviction between the MATCH and the snippet re-read.

        The patch goes in *after* the index is warm on purpose: installed
        earlier, the refresh flags the file unreadable and deletes its
        postings, so it never reaches the winner loop this covers at all.
        """
        seed_markdown("arxiv", "2301.00001", "# Real\n\nattention here.\n")
        seed_markdown("arxiv", "ghost", "# Ghost\n\nattention too.\n")
        assert len(corpus.search("attention")) == 2

        self._break_reads_of(monkeypatch, "ghost.md")
        hits = corpus.search("attention")

        assert [h["canonical_id"] for h in hits] == ["2301.00001"]

    def test_a_long_document_matching_a_universal_term_still_scores_above_zero(self):
        """The documented invariant: every returned hit scores strictly above zero.

        FTS5 clamps a degenerate IDF (a term in every document) to 1e-6, then
        the BM25 length normalisation scales it *down* — a long document lands
        near 5e-08, which any fixed number of decimal places reports as 0.0.
        """
        seed_markdown(
            "arxiv",
            "long",
            "# Long\n\ncommon " + " ".join(f"w{j}" for j in range(40000)),
        )
        for i in range(40):
            seed_markdown("arxiv", f"tiny{i}", f"# T{i}\n\ncommon tiny\n")

        hits = corpus.search("common", top_k=50)

        assert len(hits) == 41
        assert all(h["score"] > 0 for h in hits)
        assert [h for h in hits if h["canonical_id"] == "long"]

    def test_scores_are_corpus_global_not_per_namespace(self):
        # `namespace` selects which documents come back, not how they rank.
        seed_markdown("arxiv", "a", "# A\n\nattention model here.\n")
        seed_markdown("manual", "b", "# B\n\nattention attention model.\n")

        unfiltered = {h["canonical_id"]: h["score"] for h in corpus.search("attention")}
        filtered = corpus.search("attention", namespace="manual")

        assert [h["canonical_id"] for h in filtered] == ["b"]
        assert filtered[0]["score"] == unfiltered["b"]

    def test_top_k_boundary_and_clamp(self):
        cap = corpus.MAX_TOP_K
        for i in range(cap + 5):
            seed_markdown("arxiv", f"p{i:03d}", f"# P{i}\n\nattention model.\n")

        assert len(corpus.search("attention", top_k=cap)) == cap
        assert len(corpus.search("attention", top_k=cap + 1)) == cap

    def test_multi_slash_doi_round_trips_losslessly_when_stored_via_papers(self):
        """A DOI with multiple slashes and underscores cannot be inverted from its stem
        alone, but ``store_markdown_and_index`` records ``canonical_id`` in the sections
        index and ``corpus`` persists it in ``files.canonical_id``.
        """
        canonical = "10.1000/sub/part_1"
        md_path = stems.markdown_path("manual", canonical)
        papers.store_markdown_and_index(
            "manual",
            canonical,
            md_path,
            "# Multi-Slash Paper\n\nUnique token xylophone appears here.\n",
            "imported",
        )

        hits = corpus.search("xylophone")
        assert [h["canonical_id"] for h in hits] == [canonical]

        # An unindexable paper with a multi-slash DOI also preserves its exact canonical_id.
        unidx_canonical = "10.1000/empty/doc_2"
        unidx_path = stems.markdown_path("manual", unidx_canonical)
        papers.store_markdown_and_index(
            "manual",
            unidx_canonical,
            unidx_path,
            "   ---   \n",
            "imported",
        )
        bad = corpus.unindexable(namespace="manual")
        assert any(r["canonical_id"] == unidx_canonical for r in bad)


# ---------------------------------------------------------------------------
# MCP tool wiring
# ---------------------------------------------------------------------------


class TestSearchCachedPapersTool:
    @pytest.mark.asyncio
    async def test_tool_returns_documented_envelope(self):
        seed_markdown(
            "arxiv",
            "1706.03762",
            "# Attention Is All You Need\n\nThe transformer model.\n",
        )
        result = await search.search_cached_papers("transformer")
        assert result["query"] == "transformer"
        assert result["result_count"] == 1
        assert isinstance(result["results"], list)
        assert result["results"][0]["canonical_id"] == "1706.03762"

    @pytest.mark.asyncio
    async def test_tool_empty_corpus(self):
        result = await search.search_cached_papers("anything")
        assert result["result_count"] == 0
        assert result["results"] == []

    @pytest.mark.asyncio
    async def test_tool_threads_top_k_at_both_bounds(self):
        for i in range(3):
            seed_markdown("arxiv", f"230{i}.00001", "# T\n\ntransformer.\n")

        one = await search.search_cached_papers("transformer", top_k=1)
        assert one["result_count"] == 1

        many = await search.search_cached_papers("transformer", top_k=corpus.MAX_TOP_K)
        assert many["result_count"] == 3

    @pytest.mark.asyncio
    async def test_tool_threads_normalize_and_force_refresh(self, monkeypatch):
        seen = {}
        original = corpus.search

        def spy(query, **kwargs):
            seen.update(kwargs)
            return original(query, **kwargs)

        monkeypatch.setattr(corpus, "search", spy)

        await search.search_cached_papers(
            "cafe", top_k=3, namespace="arxiv", normalize=True, force_refresh=True
        )
        assert seen == {
            "top_k": 3,
            "namespace": "arxiv",
            "normalize": True,
            "force_refresh": True,
        }

    @pytest.mark.asyncio
    async def test_normalize_folds_diacritics_on_both_sides(self):
        seed_markdown("arxiv", "2301.00009", "# T\n\nGutiérrez method.\n")

        assert (await search.search_cached_papers("Gutierrez"))["result_count"] == 0
        folded = await search.search_cached_papers("Gutierrez", normalize=True)
        assert folded["result_count"] == 1

    @pytest.mark.asyncio
    async def test_the_top_k_bound_is_the_engine_constant(self):
        field = search.search_cached_papers.__annotations__["top_k"].__metadata__[0]
        assert field.metadata[1].le == corpus.MAX_TOP_K

    @pytest.mark.asyncio
    async def test_tool_namespace_filter(self):
        seed_markdown("arxiv", "2301.00001", "# Arxiv\n\ntransformer model.\n")
        seed_markdown("manual", "my-paper", "# Manual\n\ntransformer model.\n")
        result = await search.search_cached_papers("transformer", namespace="manual")
        assert result["result_count"] == 1
        assert result["results"][0]["namespace"] == "manual"


class TestSnippetOffsetUnderLowercaseExpansion:
    @pytest.mark.parametrize("normalize", [False, True], ids=["default", "normalized"])
    def test_offset_survives_expanding_lowercase(self, normalize):
        # U+0130 'İ'.lower() == 'i' + combining dot (2 chars), so markdown.lower()
        # is LONGER than the original. Both default and normalized paths must map
        # the match offset back to the ORIGINAL markdown without drifting.
        body = (
            "# Title\n\n"
            "## Intro\n\n" + ("İ" * 300) + "\n\n"
            "## Methods\n\nThe transformer architecture is described here.\n\n"
            "## Results\n\nUnrelated closing prose about evaluation.\n"
        )
        seed_markdown("manual", "p", body)
        hits = corpus.search("transformer", normalize=normalize)
        assert len(hits) == 1
        assert hits[0]["section"] == "Methods"
        assert "transformer" in hits[0]["snippet"].lower()


class TestQueryTokenizationMatchesTheIndex:
    """The query and the documents must be tokenised by the same tokenizer.

    Regression: after the move to FTS5 the documents were tokenised by SQLite
    while the query still went through ``_content_tokens`` — an ASCII-only regex
    written back when this module did its own indexing. It split "Gutiérrez"
    into ``guti OR rrez``, which matched nothing, even though the document had
    indexed cleanly as a single token.
    """

    @pytest.fixture
    def accented(self):
        seed_markdown(
            "arxiv",
            "2301.00002",
            "# Survey\n\n## Refs\n\nMethod introduced by Gutiérrez et al.\n",
        )

    @pytest.mark.parametrize(
        ("query", "normalize", "expected"),
        [
            ("Gutiérrez", False, ["2301.00002"]),
            ("gutierrez", False, []),
            ("gutierrez", True, ["2301.00002"]),
            ("Gutiérrez", True, ["2301.00002"]),
        ],
    )
    def test_accented_document_matching(self, accented, query, normalize, expected):
        hits = corpus.search(query, normalize=normalize)
        assert [h["canonical_id"] for h in hits] == expected

    @pytest.mark.parametrize("query", ["NOT", "OR", "*", "-", "a:b", 'quote"inside', "( )", "^"])
    def test_fts_syntax_in_a_query_never_raises(self, accented, query):
        # Every term is quoted, so operators are matched literally rather
        # than parsed — an unquoted one would make FTS5 reject the whole
        # expression.
        assert isinstance(corpus.search(query), list)

    def test_multiword_query_ors_its_terms(self):
        seed_markdown("arxiv", "a", "# A\n\nattention only here\n")
        seed_markdown("arxiv", "b", "# B\n\ntransformer only here\n")
        found = {h["canonical_id"] for h in corpus.search("attention transformer")}
        assert found == {"a", "b"}

    @pytest.mark.parametrize("query", ["", "   ", "\n\t"])
    def test_empty_and_whitespace_queries_return_nothing(self, accented, query):
        assert corpus.search(query) == []


class TestNonLatinQueryReachesTheIndex:
    """A non-Latin query must reach FTS5 rather than being gated out.

    Follow-on regression from the same root cause as
    ``TestQueryTokenizationMatchesTheIndex``: that fix rebuilt the MATCH
    expression from raw words, but ``search`` still *gated* on
    ``_content_tokens(query)`` being non-empty. A query of purely non-Latin words
    tokenises to ``[]`` under that ASCII regex, so the search returned early
    and reported nothing — even though the document had indexed the term and
    a raw ``MATCH`` against the very same index found it.
    """

    @pytest.fixture
    def mixed(self):
        seed_markdown(
            "arxiv",
            "2301.00003",
            "# Attention\n\n## Methods\n\nWe trained it.\n\n"
            "## Results\n\nJapanese: 注意力機構. Russian: Нейронные сети.\n",
        )

    def test_document_is_indexed_not_skipped(self, mixed):
        corpus.search("attention")
        assert corpus.unindexable() == []

    @pytest.mark.parametrize("query", ["注意力機構", "Нейронные"])
    def test_non_latin_query_finds_and_locates_chainable_hit(self, mixed, query):
        # The whole point of #54's section_index: a hit that resolves to the
        # document head with section None is a dead end for the agent.
        (hit,) = corpus.search(query)
        assert hit["canonical_id"] == "2301.00003"
        assert hit["section"] == "Results"
        assert hit["section_index"] is not None
        assert hit["char_offset"] > 0

    def test_accented_hit_is_chainable_too(self):
        # ``_content_tokens`` mangles "Gutiérrez" into guti/rrez, neither of which
        # appears in the text, so snippet centring found nothing and the hit
        # came back with no section.
        seed_markdown(
            "arxiv",
            "a",
            "# Paper\n\n## Intro\n\nnothing.\n\n## Results\n\nBy Ana Gutiérrez.\n",
        )
        (hit,) = corpus.search("Gutiérrez")
        assert hit["section"] == "Results"
        assert hit["char_offset"] > 0


class TestStopwordsStayOutOfTheMatchExpression:
    """Stopwords must be filtered from the query, not just from ``_content_tokens``.

    FTS5 indexes the *raw* markdown under ``unicode61``, which strips neither
    stopwords nor single characters. Once the MATCH expression was built from
    raw words, "the" became a real search term matching essentially every
    document in the corpus.
    """

    @pytest.fixture
    def markdown_corpus(self):
        seed_markdown("arxiv", "relevant", "# A\n\nThe transformer model.\n")
        seed_markdown("arxiv", "irrelevant", "# B\n\nThe cat sat on the mat.\n")

    def test_stopword_does_not_drag_in_unrelated_documents(self, markdown_corpus):
        found = {h["canonical_id"] for h in corpus.search("the transformer")}
        assert found == {"relevant"}

    @pytest.mark.parametrize("query", ["the and of", "a", "x"])
    def test_filtered_queries_match_nothing(self, markdown_corpus, query):
        assert corpus.search(query) == []

    @pytest.mark.parametrize("char", ["x", "ß", "Ω", "ﬁ", "İ"])
    def test_one_character_is_one_character_however_it_lowercases(self, char):
        """The filter measures the word, not its lowercase expansion.

        'İ' lowercases to two characters, so a check on the lowered length let
        exactly one single-character query through while dropping every other.
        """
        assert corpus._query_words(char) == []

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("the transformer", '"transformer"'),
            ("the", ""),
            # Inside a quoted phrase only `"` is special to FTS5; doubling escapes it.
            ('quote"inside', '"quote""inside"'),
            ("attention attention", '"attention"'),
            ("attention model attention", '"attention" OR "model"'),
            # FTS5 lowercases, so case-variant repeats collapse to one term.
            ("Attention attention", '"Attention"'),
            ("BERT bert Bert", '"BERT"'),
            # `unicode61` treats NUL as a separator.
            ("attention\x00model", '"attention" OR "model"'),
        ],
    )
    def test_fts_query_normalization(self, query, expected):
        assert corpus._fts_query(query) == expected

    def test_empty_match_expression_short_circuits_before_indexing(self, monkeypatch):
        # An empty MATCH expression is a syntax error to FTS5, and there is
        # no reason to walk the corpus to discover the query was empty.
        called = False

        def _boom(**kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(corpus, "_refresh_index", _boom)
        assert corpus.search("the") == []
        assert not called


class TestBm25StatisticsStayHonest:
    """FTS5 cannot decrement a contentless table's corpus statistics on DELETE,
    so a replaced or removed document inflates the N and average length
    ``bm25()`` divides by. Unbounded, that stops rare terms out-ranking common
    ones — the index returns different papers for the same query and files.
    """

    @staticmethod
    def _seed_corpus(n=60):
        """`rare` in four papers, `neural` in a third of them."""
        for i in range(n):
            body = ("neural network " * 20) if i % 3 == 0 else ("protein folding " * 20)
            if i in (1, 2, 4, 5):
                body += " rare"
            seed_markdown("arxiv", f"2301.{i:05d}", f"# Paper {i}\n\n{body} unique{i}\n")

    @staticmethod
    def _churn_counter():
        con = sqlite3.connect(cache.CACHE_ROOT / "__search_index__" / "index.db")
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'stat_churn'").fetchone()
            return int(row["value"]) if row else 0
        finally:
            con.close()

    def test_forced_refresh_scores_are_reproducible(self):
        self._seed_corpus()
        first = corpus.search("neural rare", top_k=5, force_refresh=True)
        for _ in range(10):
            corpus.search("neural rare", top_k=5, force_refresh=True)
        assert corpus.search("neural rare", top_k=5, force_refresh=True) == first

    def test_forced_refresh_keeps_a_rare_term_out_ranking_a_common_one(self):
        self._seed_corpus()
        expected = [h["canonical_id"] for h in corpus.search("neural rare", top_k=4)]
        assert expected == ["2301.00001", "2301.00002", "2301.00004", "2301.00005"]
        for _ in range(20):
            corpus.search("warm", force_refresh=True)
        after = [h["canonical_id"] for h in corpus.search("neural rare", top_k=4)]
        assert after == expected

    def test_a_forced_refresh_leaves_the_counter_clear(self):
        self._seed_corpus(n=5)
        corpus.search("neural", force_refresh=True)
        assert self._churn_counter() == 0

    def test_replacing_documents_accumulates_churn_then_resets(self):
        self._seed_corpus(n=5)
        corpus.search("neural")
        assert self._churn_counter() == 0

        path = cache.CACHE_ROOT / "arxiv" / "markdown" / "2301.00000.md"
        for i in range(4):
            path.write_text(f"# Paper 0\n\nneural network revision {i}\n")
            os.utime(path, (1000 + i, 1000 + i))
            corpus.search("neural")
        # Four replacements against five recorded files: under the threshold.
        assert self._churn_counter() == 4

        path.write_text("# Paper 0\n\nneural network revision final\n")
        os.utime(path, (2000, 2000))
        corpus.search("neural")
        assert self._churn_counter() == 5

        # The threshold is read before the walk, from what previous refreshes
        # recorded, so the reset lands on the next search rather than this one.
        corpus.search("neural")
        assert self._churn_counter() == 0

    def test_a_removed_paper_counts_as_churn(self):
        self._seed_corpus(n=5)
        corpus.search("neural")
        (cache.CACHE_ROOT / "arxiv" / "markdown" / "2301.00001.md").unlink()
        corpus.search("neural")
        assert self._churn_counter() == 1

    def test_an_unreadable_counter_forces_a_reset_rather_than_trusting_it(self):
        self._seed_corpus(n=5)
        corpus.search("neural")
        con = sqlite3.connect(cache.CACHE_ROOT / "__search_index__" / "index.db")
        with con:
            con.execute("INSERT OR REPLACE INTO meta VALUES ('stat_churn', 'not-a-number')")
        con.close()
        assert corpus.search("neural", top_k=3)


# ---------------------------------------------------------------------------
# Unindexable and non-Latin documents
# ---------------------------------------------------------------------------


class TestUnindexableDocumentsAreReported:
    """A document FTS5 derives no terms from can never match, so it is
    recorded with a reason rather than being silently absent from the corpus.

    "No terms" means what ``unicode61`` means by it — no letter or digit in
    any script.
    """

    @pytest.fixture
    def markdown_corpus(self):
        seed_markdown("manual", "english", "# A\n\nTransformer attention.\n")
        punct = seed_markdown("manual", "punctuation", "# ---\n\n... !!! ??? ***\n")
        seed_markdown("manual", "emoji", "# \U0001f642\n\n\U0001f600 \U0001f389\n")
        return punct.parent

    def test_tokenless_documents_are_recorded_not_dropped(self, markdown_corpus):
        reported = corpus.unindexable()
        stems_found = {r["stem"] for r in reported}
        assert stems_found == {"punctuation", "emoji"}
        assert all(r["reason"] == "no_indexable_tokens" for r in reported)

    def test_a_tokenless_document_leaves_no_postings(self, markdown_corpus):
        corpus.search("transformer")
        con = corpus._connect()
        try:
            rowids = {
                r["rowid"]
                for r in con.execute(
                    "SELECT rowid FROM files WHERE unindexable = 'no_indexable_tokens'"
                )
            }
            assert rowids, "the fixture seeds two tokenless papers"
            for table in ("fts", "fts_norm"):
                indexed = {r[0] for r in con.execute(f"SELECT rowid FROM {table}")}
                assert not (rowids & indexed)
        finally:
            con.close()

    def test_indexable_documents_are_not_reported(self, markdown_corpus):
        assert "english" not in {r["stem"] for r in corpus.unindexable()}

    def test_namespace_filter_applies(self, markdown_corpus):
        assert corpus.unindexable("arxiv") == []
        assert len(corpus.unindexable("manual")) == 2

    def test_search_still_returns_the_indexable_paper(self, markdown_corpus):
        hits = corpus.search("transformer", top_k=5)
        assert [h["canonical_id"] for h in hits] == ["english"]

    def test_an_empty_document_is_reported(self):
        seed_markdown("manual", "blank", "")
        assert {r["stem"] for r in corpus.unindexable()} == {"blank"}

    def test_a_document_that_becomes_indexable_is_promoted(self, markdown_corpus):
        assert len(corpus.unindexable()) == 2
        seed_markdown("manual", "punctuation", "# Title\n\nattention mechanism study.\n")
        reported = corpus.unindexable()
        assert {r["stem"] for r in reported} == {"emoji"}
        assert "punctuation" in {h["canonical_id"] for h in corpus.search("attention")}

    def test_a_deleted_document_is_pruned_from_the_report(self, markdown_corpus):
        (markdown_corpus / "punctuation.md").unlink()
        assert {r["stem"] for r in corpus.unindexable()} == {"emoji"}


class TestNonLatinDocumentsAreIndexedNotReported:
    """A paper in a non-Latin script is indexed, searchable, and not reported."""

    @pytest.fixture
    def markdown_corpus(self):
        seed_markdown("manual", "russian", "# Сети\n\nнейронных сетей.\n")
        seed_markdown("manual", "greek", "# Δίκτυα\n\nνευρωνικά δίκτυα.\n")
        seed_markdown("manual", "japanese", "# 研究\n\n用語 注意力機構 が現れる。\n")

    def test_none_are_reported_unindexable(self, markdown_corpus):
        assert corpus.unindexable() == []

    @pytest.mark.parametrize(
        ("query", "expected"),
        [("нейронных", "russian"), ("νευρωνικά", "greek"), ("注意力機構", "japanese")],
    )
    def test_each_is_findable_in_its_own_script(self, markdown_corpus, query, expected):
        assert [h["canonical_id"] for h in corpus.search(query)] == [expected]

    def test_cjk_matches_whole_runs_not_substrings(self):
        seed_markdown("manual", "run", "# 研究\n\n注意力機構の研究。\n")

        assert [h["canonical_id"] for h in corpus.search("注意力機構の研究")] == ["run"]
        assert corpus.search("注意力機構") == []
        assert corpus.unindexable() == []
