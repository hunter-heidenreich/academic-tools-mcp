---
trigger: model_decision
description: PMLR provider and parser contracts.
paths:
  - "src/academic_tools_mcp/providers/pmlr.py"
  - "src/academic_tools_mcp/providers/pmlr_parse.py"
---

# PMLR

Static HTML proceedings client for `proceedings.mlr.press` (ICML, AISTATS, COLT, CoRL, CHIL).

- **No auth required.** Published volumes are immutable, so volume indexes and paper
  pages cache for 30 days (1 HTTP hit per volume for any number of local searches);
  the root volume catalog caches for 7 days.
- **ID shape:** `pmlr:v<N>/<slug>` or `proceedings.mlr.press/v<N>/<slug>.html`
  (or `.pdf`), normalized to lowercase `v<N>/<slug>`. Bare strings are never claimed.
- **Slash restoration:** `corpus._restore_slashes` maps `v<N>_<slug>` back to
  `v<N>/<slug>` so cached corpus hits chain back cleanly.
- **Verbatim BibTeX:** Parsed directly from `<code id="bibtex">`, with a synthesized
  `@inproceedings` fallback in `bibtex.generate_pmlr_bibtex` if absent.
