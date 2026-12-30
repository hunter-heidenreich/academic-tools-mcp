---
trigger: model_decision
description: Design contracts for BM25 corpus search over converted markdown.
paths:
  - "src/academic_tools_mcp/corpus.py"
---

# Corpus search — BM25 over converted markdown

## Cross-module contracts

- **`_resolve_canonical_id` prefers `papers.recorded_canonical_id(namespace, stem)` and
  falls back to `_filename_to_canonical`** — a stem that doesn't round-trip is a hit
  that goes nowhere. Persisting `canonical_id` in `files` during `_reindex_file` lets
  multi-slash DOIs (`10.1000/sub/part_1`) survive `safe_stem`'s `"/" -> "_"` mapping,
  while `_filename_to_canonical` remains the fallback for bare markdown files without a
  sections index. The router and the inverter must be built from the same exported
  patterns (`arxiv.OLD_ARCHIVE_PATTERN`, `biorxiv.DOI_PREFIX`); spell either out
  again and they drift.
- **`search` must keep taking its section from `papers.section_at_offset` and its
  title from `papers.first_section_heading`** — never a local heading scan.
- **`unindexable` records carry `canonical_id`**, resolved by the same
  `_resolve_canonical_id` a hit uses, so both readers of the `files` table name a
  paper identically and the "use `find_in_paper` on them" advice is actionable.

## Two FTS5 facts, and what they cost

**FTS5 cannot decrement a contentless table's corpus statistics on `DELETE`**, so
every replaced document permanently inflates the `N` and average length `bm25()`
divides by. Unbounded, that is not cosmetic: as `N` inflates, a rare term's IDF and
a common term's converge, rarity stops being rewarded, and **the same query over the
same files returns different papers.** `_reset_postings` and `_churn` exist for that.

**`unicode61` does not segment CJK**, so a whitespace- or punctuation-delimited run
is one token — a deliberate trade against `trigram`'s index size, measured in
`CHANGELOG.md`. Separately, `unicode61` treats `_` as a separator while Python's
`\b` counts it as a word character, so `attention_model` is findable but not
centrable.

## Two edits that look safe and aren't

- **A broken index is not an empty corpus.** Quoting every word left FTS5 no syntax
  error to raise here, so a blanket `except sqlite3.Error` only swallows "database
  is locked" / "no such table" and answers a real question with a confident "none"
  — the exact failure `unindexable` exists to prevent.
- **Keep `_STOPWORDS` deliberately under-aggressive.** It is far shorter than a
  standard English list because words that carry content here must stay out of it.
