---
trigger: model_decision
description: NeurIPS provider and parser contracts.
paths:
  - "src/academic_tools_mcp/providers/neurips.py"
  - "src/academic_tools_mcp/providers/neurips_parse.py"
---

# NeurIPS

Static HTML proceedings client for `proceedings.neurips.cc` (1987–present).

- **No auth required.** Annual indexes and paper pages are immutable once published,
  so both cache for 30 days (1 HTTP hit per year for any number of local searches).
- **ID shape:** `neurips:<year>/<hash>` or `proceedings.neurips.cc` / `papers.nips.cc`
  paper URLs (`.html`, `.pdf`, or `.bib`), normalized to lowercase `<year>/<hash>`.
  Bare strings are never claimed.
- **Track-agnostic lookup:** `get_paper` tries `-Abstract-Conference.html`, then
  legacy `-Abstract.html`, then `-Abstract-Datasets_and_Benchmarks_Track.html` (or
  the caller's exact `.html` URL first), then best-effort fetches `-Bibtex.bib`.
- **Slash restoration:** `corpus._restore_slashes` maps `<year>_<hash>` back to
  `<year>/<hash>` so cached corpus hits chain back cleanly.
