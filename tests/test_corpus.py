"""Tests for the BM25 search over cached markdown files."""

import os
import sqlite3
from pathlib import Path

import pytest

from academic_tools_mcp import corpus, papers, routing, server
from academic_tools_mcp.store import cache, stems
from tests.helpers.conversion_fakes import seed_markdown

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def corpus_cache():
    """The per-test cache root, already redirected by ``conftest``.

    A second redirect here would only move the corpus somewhere the other
    suites don't look; ``_isolate_cache_root`` is autouse and points
    ``cache.CACHE_ROOT`` at this test's ``tmp_path``, which is what
    ``corpus`` reads at call time.
    """
    return cache.CACHE_ROOT


# ---------------------------------------------------------------------------
# Tokenisation
# ---------------------------------------------------------------------------


class TestContentTokens:
    def test_lowercases_and_drops_stopwords(self):
        # "is" and "you" are stopwords; "all" is deliberately NOT a
        # stopword (it's content-bearing in academic prose).
        assert corpus._content_tokens("Attention Is All You Need") == {
            "attention",
            "all",
            "need",
        }

    def test_drops_punctuation(self):
        # Brackets, parens, commas all split tokens cleanly. Trailing
        # period on "al." gets stripped because the regex requires the
        # last char of a multi-char token to be alphanumeric — "al"
        # comes back without it.
        assert corpus._content_tokens("Vaswani et al. (2017), [1]") == {
            "vaswani",
            "et",
            "al",
            "2017",
        }

    def test_preserves_intra_word_hyphens(self):
        # Domain terms with hyphens must survive as single tokens —
        # otherwise "self-attention" can't be queried as a phrase.
        toks = corpus._content_tokens("self-attention and cross-attention")
        assert "self-attention" in toks
        assert "cross-attention" in toks

    def test_preserves_intra_word_dots(self):
        # Version strings and acronyms with dots stay intact.
        assert "bm25" in corpus._content_tokens("BM25 ranks documents")
        assert "v1.5" in corpus._content_tokens("model v1.5 fine-tuned")

    def test_drops_stopwords(self):
        # The classic stopwords are gone but content words survive.
        toks = corpus._content_tokens("the model is trained on a corpus of papers")
        for stop in ("the", "is", "on", "a", "of"):
            assert stop not in toks
        assert "model" in toks and "trained" in toks and "corpus" in toks

    def test_drops_single_char_tokens(self):
        # "x" alone is noise; "x86" is content.
        toks = corpus._content_tokens("we run x and y on x86 hardware")
        assert "x" not in toks
        assert "y" not in toks
        assert "x86" in toks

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

    def test_returns_enclosing_h2(self):
        md = "## Intro\n\nfirst\n\n## Methods\n\nsecond chunk here\n"
        idx = md.index("second chunk")
        assert papers.section_at_offset(md, idx) == (1, "Methods")

    def test_h3_does_not_open_new_section(self):
        # H3 is a sub-heading; it doesn't change which section we're in.
        md = "## Methods\n\n### Setup\n\ndetails go here\n"
        assert papers.section_at_offset(md, md.index("details")) == (0, "Methods")

    def test_a_negative_offset_resolves_to_no_section(self):
        # `search` never produces one, but the (None, None) contract is what
        # lets the caller destructure unconditionally.
        assert papers.section_at_offset("# A\n\nbody\n", -1) is None

    def test_a_document_with_no_sections_resolves_to_no_section(self):
        assert papers.section_at_offset("", 0) is None

    def test_offset_before_first_heading_is_the_preamble(self):
        # Previously returned None, leaving a preamble hit with no navigation
        # at all — even though get_section_content *does* expose that text as
        # section 0. The two now agree.
        md = "Preface text\n\n## First\n\nbody\n"
        assert papers.section_at_offset(md, 0) == (0, "Preamble")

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
        # The phrase must appear in the snippet, not just somewhere in
        # the doc — that's the whole point of centering.
        assert "variational dropout" in snippet
        assert offset is not None

    def test_prefers_cooccurring_terms(self):
        # Two regions: one has just "dropout", the other has both
        # "variational" and "dropout" close together. The cooccurring
        # region should win.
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
        # The cluster carrying three terms wins over the denser alpha-only run
        # and over the lone "delta" the window must drop on its way past.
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
        # Returns a slice from the document head, not an empty string.
        assert "introduction" in snippet

    def test_word_boundary_match(self):
        # "drop" must NOT match inside "dropout" — otherwise short
        # query terms accidentally hit substrings everywhere.
        body = "we use dropout heavily in training"
        _, offset = corpus._extract_snippet(body, {"drop"})
        # No word-boundary match → fallback to head, offset is None.
        assert offset is None

    def test_normalize_locates_accented_term_at_original_offset(self):
        # The folded query term "gutierrez" must locate the accented
        # occurrence and report an offset into the ORIGINAL markdown.
        body = "padding " * 20 + "Work by Gutiérrez here " + "padding " * 20
        _, offset = corpus._extract_snippet(body, {"gutierrez"}, normalize=True)
        assert offset is not None
        assert body[offset : offset + len("Gutiérrez")] == "Gutiérrez"


# ---------------------------------------------------------------------------
# Filename → canonical inversion
# ---------------------------------------------------------------------------


class TestFilenameToCanonical:
    def test_arxiv_new_style_passes_through(self):
        # New-style arXiv IDs have no slashes, so no inversion needed.
        assert corpus._filename_to_canonical("arxiv", "2301.00001") == "2301.00001"

    def test_arxiv_old_style_restores_slash(self):
        # Old-style IDs like hep-th/9901001 are stored with the slash
        # converted to underscore; we must restore the slash so
        # get_paper_metadata still finds them.
        assert corpus._filename_to_canonical("arxiv", "hep-th_9901001") == "hep-th/9901001"

    def test_arxiv_old_style_non_physics_restores_slash(self):
        # Old-style IDs are NOT limited to the hyphenated physics archives.
        # cs/, math/, stat/, etc. take the same archive/NNNNNNN shape and
        # must round-trip too — a hardcoded prefix list silently dropped them.
        assert corpus._filename_to_canonical("arxiv", "cs_0501001") == "cs/0501001"
        assert corpus._filename_to_canonical("arxiv", "math_0309136") == "math/0309136"

    def test_arxiv_old_style_with_subject_class_restores_slash(self):
        # Subject-class form, lowercased by canonical_arxiv_id:
        # "math.GT/0309136" → canonical "math.gt/0309136" → stem
        # "math.gt_0309136" on disk → must invert back.
        assert corpus._filename_to_canonical("arxiv", "math.gt_0309136") == "math.gt/0309136"

    def test_biorxiv_restores_single_slash(self):
        assert (
            corpus._filename_to_canonical("biorxiv", "10.1101_2024.01.01.123")
            == "10.1101/2024.01.01.123"
        )

    def test_acl_anthology_stem_is_the_anthology_id(self):
        # The key is the Anthology ID, which carries no slash to restore.
        assert (
            corpus._filename_to_canonical("acl_anthology", "2023.acl-long.1") == "2023.acl-long.1"
        )
        assert corpus._filename_to_canonical("acl_anthology", "P16-1160") == "P16-1160"

    def test_manual_freeform_label_passes_through(self):
        # A label that isn't DOI-shaped has no slash to restore.
        assert corpus._filename_to_canonical("manual", "my-imported-paper") == "my-imported-paper"

    def test_manual_publisher_doi_restores_slash(self):
        # resolve_target sends every non-arXiv/bioRxiv/ACL DOI to the manual
        # namespace, so most manual stems are publisher DOIs. The registrant is
        # digits only, so the first "_" after it is unambiguously the slash —
        # without restoring it the hit's canonical_id chains nowhere.
        assert (
            corpus._filename_to_canonical("manual", "10.1038_s41586-021-03819-2")
            == "10.1038/s41586-021-03819-2"
        )

    def test_manual_only_the_registrant_slash_is_restored(self):
        # A suffix underscore is left alone: only the slash the registrant
        # prefix introduced is decidable.
        assert corpus._filename_to_canonical("manual", "10.1234_a_b") == "10.1234/a_b"

    def test_percent_escapes_are_decoded(self):
        # safe_stem percent-encodes anything outside [A-Za-z0-9.-]; the
        # inversion must decode it or the id doesn't round-trip.
        stem = stems.safe_stem("10.1002/(sici)1097-0258")
        assert corpus._filename_to_canonical("manual", stem) == "10.1002/(sici)1097-0258"

    def test_a_literal_percent_is_not_read_as_an_escape(self):
        # safe_stem writes a literal "%" as "%25", so one unquote is its exact
        # inverse and can't manufacture an escape that was never there.
        stem = stems.safe_stem("10.1234/a%2fb")
        assert corpus._filename_to_canonical("manual", stem) == "10.1234/a%2fb"

    def test_arxiv_old_style_keeps_its_version(self):
        # canonical_arxiv_id deliberately keeps the version, so a versioned
        # old-style stem occurs and must invert like any other.
        assert corpus._filename_to_canonical("arxiv", "hep-th_9901001v2") == ("hep-th/9901001v2")

    def test_a_namespace_repair_that_does_not_apply_passes_through(self):
        # A bioRxiv stem that does not carry the registrant prefix has no
        # decidable slash to restore.
        assert corpus._filename_to_canonical("biorxiv", "weird_stem") == "weird_stem"

    def test_an_unknown_namespace_passes_through(self):
        assert corpus._filename_to_canonical("openalex", "10.1234_x") == "10.1234_x"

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
    def test_empty_cache_returns_empty(self, corpus_cache):
        assert corpus.search("anything") == []

    def test_no_match_returns_empty(self, corpus_cache):
        seed_markdown(
            "arxiv",
            "2301.00001",
            "# Paper\n\n## Abstract\n\nThis is about cats and dogs.\n",
        )
        assert corpus.search("variational dropout") == []

    def test_ranks_relevant_doc_first(self, corpus_cache):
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

    def test_normalize_retrieves_accented_doc(self, corpus_cache):
        # A doc whose only relevant term is accented ("Gutiérrez") is
        # invisible to an unaccented query by default, but surfaces with
        # normalize=True (query and doc both fold to "gutierrez").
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

    def test_response_shape(self, corpus_cache):
        # Lock in the contract documented in the tool description so
        # an agent can branch on it without feature-detecting. We give
        # the body enough volume that the snippet centre is solidly
        # inside the Methods section, not in the title heading.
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

    def test_top_k_caps_results(self, corpus_cache):
        for i in range(5):
            seed_markdown(
                "arxiv",
                f"230{i}.00001",
                f"# Paper {i}\n\n## Abstract\n\nattention is the topic.\n",
            )
        hits = corpus.search("attention", top_k=2)
        assert len(hits) == 2

    def test_namespace_filter(self, corpus_cache):
        # Only the manual hit should come back when namespace="manual".
        seed_markdown(
            "arxiv",
            "2301.00001",
            "# Arxiv paper\n\nattention mechanism here.\n",
        )
        seed_markdown(
            "manual",
            "my-paper",
            "# Manual paper\n\nattention mechanism here.\n",
        )
        hits = corpus.search("attention", namespace="manual")
        assert len(hits) == 1
        assert hits[0]["namespace"] == "manual"
        assert hits[0]["canonical_id"] == "my-paper"

    def test_acl_canonical_id_restored_in_results(self, corpus_cache):
        # Filename → canonical inversion must run on the way out so the
        # agent can pass canonical_id back into get_paper_metadata.
        seed_markdown(
            "acl_anthology",
            "2023.acl-long.1",
            "# Some ACL paper\n\nattention.\n",
        )
        hits = corpus.search("attention")
        assert hits[0]["canonical_id"] == "2023.acl-long.1"

    def test_zero_score_hits_dropped(self, corpus_cache):
        # An empty markdown file shouldn't surface as a phantom hit.
        seed_markdown(
            "arxiv",
            "2301.99999",
            "",
        )
        seed_markdown(
            "arxiv",
            "1706.03762",
            "# Real paper\n\nattention everywhere.\n",
        )
        hits = corpus.search("attention")
        assert all(h["score"] > 0 for h in hits)
        assert all(h["canonical_id"] != "2301.99999" for h in hits)

    def test_top_k_zero_returns_empty(self, corpus_cache):
        # top_k=0 means "give me none" — it must not silently return one hit.
        seed_markdown("arxiv", "2301.00001", "# x\n\nattention.\n")
        assert corpus.search("attention", top_k=0) == []

    def test_top_k_negative_returns_empty(self, corpus_cache):
        seed_markdown("arxiv", "2301.00001", "# x\n\nattention.\n")
        assert corpus.search("attention", top_k=-5) == []

    def test_tie_break_is_deterministic_by_stem(self, corpus_cache):
        # Identical content → identical BM25 score. Pre-fix, equal-scored hits
        # fell back to entry insertion order, which drifts as new files are
        # appended to the incremental index. Seed b, c first (so the index
        # holds them in that order), then add a which is appended LAST — the
        # output must still be sorted by (namespace, stem), not insertion order.
        content = "# Doc\n\n## Abstract\n\nattention transformer model.\n"
        seed_markdown("arxiv", "b", content)
        seed_markdown("arxiv", "c", content)
        corpus.search("attention")  # builds index with entries [b, c]
        seed_markdown("arxiv", "a", content)  # appended at end
        hits = corpus.search("attention")
        assert [h["canonical_id"] for h in hits] == ["a", "b", "c"]

    def test_a_hit_the_snippet_scan_cannot_locate_reports_no_section(self, corpus_cache):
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

    def test_unreadable_file_does_not_fail_the_refresh(self, corpus_cache, monkeypatch):
        # A file that cannot be read at index time is flagged, not fatal.
        seed_markdown("arxiv", "2301.00001", "# Real\n\nattention here.\n")
        seed_markdown("arxiv", "ghost", "attention too\n")

        self._break_reads_of(monkeypatch, "ghost.md")
        hits = corpus.search("attention")

        assert [h["canonical_id"] for h in hits] == ["2301.00001"]

    def test_a_winner_that_vanishes_before_the_snippet_read_is_skipped(
        self, corpus_cache, monkeypatch
    ):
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

    def test_a_long_document_matching_a_universal_term_still_scores_above_zero(self, corpus_cache):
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

    def test_scores_are_corpus_global_not_per_namespace(self, corpus_cache):
        # `namespace` selects which documents come back, not how they rank.
        seed_markdown("arxiv", "a", "# A\n\nattention model here.\n")
        seed_markdown("manual", "b", "# B\n\nattention attention model.\n")

        unfiltered = {h["canonical_id"]: h["score"] for h in corpus.search("attention")}
        filtered = corpus.search("attention", namespace="manual")

        assert [h["canonical_id"] for h in filtered] == ["b"]
        assert filtered[0]["score"] == unfiltered["b"]

    def test_top_k_boundary_and_clamp(self, corpus_cache):
        # Exactly at the cap must pass; one past it must clamp. A one-document
        # corpus makes both assertions vacuous.
        cap = corpus.MAX_TOP_K
        for i in range(cap + 5):
            seed_markdown("arxiv", f"p{i:03d}", f"# P{i}\n\nattention model.\n")

        assert len(corpus.search("attention", top_k=cap)) == cap
        assert len(corpus.search("attention", top_k=cap + 1)) == cap

    def test_multi_slash_doi_round_trips_losslessly_when_stored_via_papers(self, corpus_cache):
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
    async def test_tool_returns_documented_envelope(self, corpus_cache):
        seed_markdown(
            "arxiv",
            "1706.03762",
            "# Attention Is All You Need\n\nThe transformer model.\n",
        )
        result = await server.search_cached_papers("transformer")
        assert result["query"] == "transformer"
        assert result["result_count"] == 1
        assert isinstance(result["results"], list)
        assert result["results"][0]["canonical_id"] == "1706.03762"

    @pytest.mark.asyncio
    async def test_tool_empty_corpus(self, corpus_cache):
        result = await server.search_cached_papers("anything")
        assert result["result_count"] == 0
        assert result["results"] == []

    @pytest.mark.asyncio
    async def test_tool_threads_top_k_at_both_bounds(self, corpus_cache):
        for i in range(3):
            seed_markdown("arxiv", f"230{i}.00001", "# T\n\ntransformer.\n")

        one = await server.search_cached_papers("transformer", top_k=1)
        assert one["result_count"] == 1

        # At the engine's cap must pass; the Field bound is that constant.
        many = await server.search_cached_papers("transformer", top_k=corpus.MAX_TOP_K)
        assert many["result_count"] == 3

    @pytest.mark.asyncio
    async def test_tool_threads_normalize_and_force_refresh(self, corpus_cache, monkeypatch):
        # Neither flag was passed through the tool in any test, so the
        # keyword wiring into corpus.search was unverified.
        seen = {}
        original = corpus.search

        def spy(query, **kwargs):
            seen.update(kwargs)
            return original(query, **kwargs)

        monkeypatch.setattr(corpus, "search", spy)

        await server.search_cached_papers(
            "cafe", top_k=3, namespace="arxiv", normalize=True, force_refresh=True
        )
        assert seen == {
            "top_k": 3,
            "namespace": "arxiv",
            "normalize": True,
            "force_refresh": True,
        }

    @pytest.mark.asyncio
    async def test_normalize_folds_diacritics_on_both_sides(self, corpus_cache):
        seed_markdown("arxiv", "2301.00009", "# T\n\nGutiérrez method.\n")

        assert (await server.search_cached_papers("Gutierrez"))["result_count"] == 0
        folded = await server.search_cached_papers("Gutierrez", normalize=True)
        assert folded["result_count"] == 1

    @pytest.mark.asyncio
    async def test_the_top_k_bound_is_the_engine_constant(self):
        # Not a number transcribed at the boundary.
        field = server.search_cached_papers.__annotations__["top_k"].__metadata__[0]
        assert field.metadata[1].le == corpus.MAX_TOP_K

    @pytest.mark.asyncio
    async def test_tool_namespace_filter(self, corpus_cache):
        seed_markdown(
            "arxiv",
            "2301.00001",
            "# Arxiv\n\ntransformer model.\n",
        )
        seed_markdown(
            "manual",
            "my-paper",
            "# Manual\n\ntransformer model.\n",
        )
        result = await server.search_cached_papers("transformer", namespace="manual")
        assert result["result_count"] == 1
        assert result["results"][0]["namespace"] == "manual"


class TestSnippetOffsetUnderLowercaseExpansion:
    def test_default_path_offset_survives_expanding_lowercase(self, corpus_cache):
        # U+0130 'İ'.lower() == 'i' + combining dot (2 chars), so markdown.lower()
        # is LONGER than the original. On the default (normalize=False) path the
        # match offset is taken in the lowered string but used to slice the
        # ORIGINAL markdown and to attribute a section — every preceding 'İ'
        # drifts that offset one char to the right. A big İ block before the
        # query term pushes the snippet/section off the real match entirely.
        body = (
            "# Title\n\n"
            "## Intro\n\n" + ("İ" * 300) + "\n\n"
            "## Methods\n\nThe transformer architecture is described here.\n\n"
            "## Results\n\nUnrelated closing prose about evaluation.\n"
        )
        seed_markdown("manual", "p", body)
        hits = corpus.search("transformer")
        assert len(hits) == 1
        assert hits[0]["section"] == "Methods"
        assert "transformer" in hits[0]["snippet"].lower()

    def test_normalize_path_offset_aligned(self, corpus_cache):
        # Regression guard: the same recipe under normalize=True must stay
        # correct (it routes through the folded index map).
        body = (
            "# Title\n\n"
            "## Intro\n\n" + ("İ" * 300) + "\n\n"
            "## Methods\n\nThe transformer architecture is described here.\n\n"
            "## Results\n\nUnrelated closing prose about evaluation.\n"
        )
        seed_markdown("manual", "p", body)
        hits = corpus.search("transformer", normalize=True)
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
    def accented(self, corpus_cache):
        seed_markdown(
            "arxiv",
            "2301.00002",
            "# Survey\n\n## Refs\n\nMethod introduced by Gutiérrez et al.\n",
        )
        return corpus_cache

    def test_accented_query_finds_accented_document(self, accented):
        hits = corpus.search("Gutiérrez")
        assert [h["canonical_id"] for h in hits] == ["2301.00002"]

    def test_unaccented_query_needs_normalize(self, accented):
        # The documented contract, unchanged: folding is opt-in.
        assert corpus.search("gutierrez") == []
        assert [h["canonical_id"] for h in corpus.search("gutierrez", normalize=True)] == [
            "2301.00002"
        ]

    def test_accented_query_also_works_under_normalize(self, accented):
        assert len(corpus.search("Gutiérrez", normalize=True)) == 1

    @pytest.mark.parametrize("query", ["NOT", "OR", "*", "-", "a:b", 'quote"inside', "( )", "^"])
    def test_fts_syntax_in_a_query_never_raises(self, accented, query):
        # Every term is quoted, so operators are matched literally rather
        # than parsed — an unquoted one would make FTS5 reject the whole
        # expression.
        assert isinstance(corpus.search(query), list)

    def test_multiword_query_ors_its_terms(self, corpus_cache):
        seed_markdown("arxiv", "a", "# A\n\nattention only here\n")
        seed_markdown("arxiv", "b", "# B\n\ntransformer only here\n")
        found = {h["canonical_id"] for h in corpus.search("attention transformer")}
        assert found == {"a", "b"}

    def test_empty_and_whitespace_queries_return_nothing(self, accented):
        for query in ("", "   ", "\n\t"):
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
    def mixed(self, corpus_cache):
        # An ordinary English paper that happens to carry non-Latin terms —
        # the realistic case. The document itself indexes fine, so there is
        # no ``unindexable`` diagnostic to warn the agent either.
        seed_markdown(
            "arxiv",
            "2301.00003",
            "# Attention\n\n## Methods\n\nWe trained it.\n\n"
            "## Results\n\nJapanese: 注意力機構. Russian: Нейронные сети.\n",
        )
        return corpus_cache

    def test_document_is_indexed_not_skipped(self, mixed):
        corpus.search("attention")
        assert corpus.unindexable() == []

    @pytest.mark.parametrize("query", ["注意力機構", "Нейронные"])
    def test_non_latin_query_finds_the_document(self, mixed, query):
        assert [h["canonical_id"] for h in corpus.search(query)] == ["2301.00003"]

    @pytest.mark.parametrize("query", ["注意力機構", "Нейронные"])
    def test_non_latin_hit_is_chainable_into_get_paper_section(self, mixed, query):
        # The whole point of #54's section_index: a hit that resolves to the
        # document head with section None is a dead end for the agent.
        (hit,) = corpus.search(query)
        assert hit["section"] == "Results"
        assert hit["section_index"] is not None
        assert hit["char_offset"] > 0

    def test_accented_hit_is_chainable_too(self, corpus_cache):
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
    def markdown_corpus(self, corpus_cache):
        seed_markdown("arxiv", "relevant", "# A\n\nThe transformer model.\n")
        seed_markdown("arxiv", "irrelevant", "# B\n\nThe cat sat on the mat.\n")
        return corpus_cache

    def test_stopword_does_not_drag_in_unrelated_documents(self, markdown_corpus):
        found = {h["canonical_id"] for h in corpus.search("the transformer")}
        assert found == {"relevant"}

    def test_an_all_stopword_query_matches_nothing(self, markdown_corpus):
        assert corpus.search("the and of") == []

    def test_single_characters_are_dropped(self, markdown_corpus):
        assert corpus.search("a") == []
        assert corpus.search("x") == []

    @pytest.mark.parametrize("char", ["x", "ß", "Ω", "ﬁ", "İ"])
    def test_one_character_is_one_character_however_it_lowercases(self, char):
        """The filter measures the word, not its lowercase expansion.

        'İ' lowercases to two characters, so a check on the lowered length let
        exactly one single-character query through while dropping every other.
        """
        assert corpus._query_words(char) == []

    def test_stopword_filtering_survives_into_the_match_expression(self):
        assert corpus._fts_query("the transformer") == '"transformer"'
        assert corpus._fts_query("the") == ""

    def test_a_quote_in_a_word_is_doubled_not_dropped(self):
        # Inside a quoted phrase only `"` is special to FTS5, and doubling is
        # how it is escaped — an unbalanced one would make the whole
        # expression a syntax error.
        assert corpus._fts_query('quote"inside') == '"quote""inside"'

    def test_a_repeated_word_contributes_one_term(self):
        assert corpus._fts_query("attention attention") == '"attention"'
        assert corpus._fts_query("attention model attention") == ('"attention" OR "model"')

    def test_a_repeat_in_another_case_is_still_one_term(self):
        """FTS5 lowercases, so two spellings are one term — and ORing a term
        with itself counts it twice in the score, skewing the ranking of a
        query that merely varied its capitalisation."""
        assert corpus._fts_query("Attention attention") == '"Attention"'
        assert corpus._fts_query("BERT bert Bert") == '"BERT"'

    def test_a_nul_splits_a_query_the_way_the_tokeniser_does(self):
        # `unicode61` treats a NUL as a separator, so the query splits on it.
        # sqlite3 binds one in a parameter fine; it is the statement text that
        # cannot carry one, and the MATCH expression is never interpolated.
        assert corpus._fts_query("attention\x00model") == '"attention" OR "model"'

    def test_empty_match_expression_short_circuits_before_indexing(self, corpus_cache, monkeypatch):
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
    def _seed_corpus(root, n=60):
        """`rare` in four papers, `neural` in a third of them."""
        for i in range(n):
            body = ("neural network " * 20) if i % 3 == 0 else ("protein folding " * 20)
            if i in (1, 2, 4, 5):
                body += " rare"
            seed_markdown("arxiv", f"2301.{i:05d}", f"# Paper {i}\n\n{body} unique{i}\n")

    @staticmethod
    def _churn_counter(root):
        con = sqlite3.connect(root / "__search_index__" / "index.db")
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'stat_churn'").fetchone()
            return int(row["value"]) if row else 0
        finally:
            con.close()

    def test_forced_refresh_scores_are_reproducible(self, corpus_cache):
        self._seed_corpus(corpus_cache)
        first = corpus.search("neural rare", top_k=5, force_refresh=True)
        for _ in range(10):
            corpus.search("neural rare", top_k=5, force_refresh=True)
        assert corpus.search("neural rare", top_k=5, force_refresh=True) == first

    def test_forced_refresh_keeps_a_rare_term_out_ranking_a_common_one(self, corpus_cache):
        self._seed_corpus(corpus_cache)
        expected = [h["canonical_id"] for h in corpus.search("neural rare", top_k=4)]
        assert expected == ["2301.00001", "2301.00002", "2301.00004", "2301.00005"]
        for _ in range(20):
            corpus.search("warm", force_refresh=True)
        after = [h["canonical_id"] for h in corpus.search("neural rare", top_k=4)]
        assert after == expected

    def test_a_forced_refresh_leaves_the_counter_clear(self, corpus_cache):
        self._seed_corpus(corpus_cache, n=5)
        corpus.search("neural", force_refresh=True)
        assert self._churn_counter(corpus_cache) == 0

    def test_replacing_documents_accumulates_churn_then_resets(self, corpus_cache):
        self._seed_corpus(corpus_cache, n=5)
        corpus.search("neural")
        assert self._churn_counter(corpus_cache) == 0

        path = corpus_cache / "arxiv" / "markdown" / "2301.00000.md"
        for i in range(4):
            path.write_text(f"# Paper 0\n\nneural network revision {i}\n")
            os.utime(path, (1000 + i, 1000 + i))
            corpus.search("neural")
        # Four replacements against five recorded files: under the threshold.
        assert self._churn_counter(corpus_cache) == 4

        path.write_text("# Paper 0\n\nneural network revision final\n")
        os.utime(path, (2000, 2000))
        corpus.search("neural")
        assert self._churn_counter(corpus_cache) == 5

        # The threshold is read before the walk, from what previous refreshes
        # recorded, so the reset lands on the next search rather than this one.
        corpus.search("neural")
        assert self._churn_counter(corpus_cache) == 0

    def test_a_removed_paper_counts_as_churn(self, corpus_cache):
        self._seed_corpus(corpus_cache, n=5)
        corpus.search("neural")
        (corpus_cache / "arxiv" / "markdown" / "2301.00001.md").unlink()
        corpus.search("neural")
        assert self._churn_counter(corpus_cache) == 1

    def test_an_unreadable_counter_forces_a_reset_rather_than_trusting_it(self, corpus_cache):
        self._seed_corpus(corpus_cache, n=5)
        corpus.search("neural")
        con = sqlite3.connect(corpus_cache / "__search_index__" / "index.db")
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
    def markdown_corpus(self, tmp_path):
        md = tmp_path / "manual" / "markdown"
        md.mkdir(parents=True)
        (md / "english.md").write_text("# A\n\nTransformer attention.\n", encoding="utf-8")
        (md / "punctuation.md").write_text("# ---\n\n... !!! ??? ***\n", encoding="utf-8")
        (md / "emoji.md").write_text("# \U0001f642\n\n\U0001f600 \U0001f389\n", encoding="utf-8")
        return md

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

    def test_an_empty_document_is_reported(self, tmp_path):
        md = tmp_path / "manual" / "markdown"
        md.mkdir(parents=True)
        (md / "blank.md").write_text("", encoding="utf-8")
        assert {r["stem"] for r in corpus.unindexable()} == {"blank"}

    def test_a_document_that_becomes_indexable_is_promoted(self, markdown_corpus):
        assert len(corpus.unindexable()) == 2
        (markdown_corpus / "punctuation.md").write_text(
            "# Title\n\nattention mechanism study.\n", encoding="utf-8"
        )
        reported = corpus.unindexable()
        assert {r["stem"] for r in reported} == {"emoji"}
        assert "punctuation" in {h["canonical_id"] for h in corpus.search("attention")}

    def test_a_deleted_document_is_pruned_from_the_report(self, markdown_corpus):
        (markdown_corpus / "punctuation.md").unlink()
        assert {r["stem"] for r in corpus.unindexable()} == {"emoji"}


class TestNonLatinDocumentsAreIndexedNotReported:
    """A paper in a non-Latin script is indexed, searchable, and not reported."""

    @pytest.fixture
    def markdown_corpus(self, tmp_path):
        md = tmp_path / "manual" / "markdown"
        md.mkdir(parents=True)
        (md / "russian.md").write_text("# Сети\n\nнейронных сетей.\n", encoding="utf-8")
        (md / "greek.md").write_text("# Δίκτυα\n\nνευρωνικά δίκτυα.\n", encoding="utf-8")
        (md / "japanese.md").write_text("# 研究\n\n用語 注意力機構 が現れる。\n", encoding="utf-8")
        return md

    def test_none_are_reported_unindexable(self, markdown_corpus):
        assert corpus.unindexable() == []

    @pytest.mark.parametrize(
        ("query", "expected"),
        [("нейронных", "russian"), ("νευρωνικά", "greek"), ("注意力機構", "japanese")],
    )
    def test_each_is_findable_in_its_own_script(self, markdown_corpus, query, expected):
        assert [h["canonical_id"] for h in corpus.search(query)] == [expected]

    def test_cjk_matches_whole_runs_not_substrings(self, tmp_path):
        md = tmp_path / "manual" / "markdown"
        md.mkdir(parents=True)
        (md / "run.md").write_text("# 研究\n\n注意力機構の研究。\n", encoding="utf-8")

        assert [h["canonical_id"] for h in corpus.search("注意力機構の研究")] == ["run"]
        assert corpus.search("注意力機構") == []
        assert corpus.unindexable() == []
