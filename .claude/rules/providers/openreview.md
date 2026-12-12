---
paths:
  - "src/academic_tools_mcp/providers/openreview.py"
  - "src/academic_tools_mcp/providers/openreview_parse.py"
---

# OpenReview

Anonymous forum search only (Unit A). Direct ID-based note lookups (`/notes?id=`)
remain behind OpenReview's authentication/challenge wall and are not implemented here.

- **Two API generations, explicit selection.** `api2.openreview.net/notes/search`
  serves 2024+ venues (ICLR 2024+, COLM, TMLR) at `20 req/min`; legacy
  `api.openreview.net/notes/search` serves pre-2024 venues (ICLR 2017–2023) at
  `5 req/min`. Callers pick `api_version` explicitly (`"v2"` default) so a 2024+
  miss never silently burns v1's tight 5 req/min budget.
- **Always pass `source=forum`.** Without it, both v1 and v2 mix `Official_Review`
  and `Official_Comment` notes into search results.
- **v2 wraps `content` values in `{"value": ...}`; v1 stores plain values.**
  `openreview_parse.unwrap_field` handles both shapes transparently.
- **DBLP mirrors outrank native submissions.** Records with `domain` / `venueid` /
  `invitation(s)` mentioning `dblp.org` are flagged `is_dblp: True` so the tool
  layer can exclude them by default (`include_dblp=False`) and `_warm_notes` skips
  caching them as native OpenReview notes.
- **Year precedence.** `cdate` is submission time (often the year before the
  conference), so `extract_year` prefers a 4-digit year from `venue` or `venueid`,
  falling back to `pdate`, then `odate`, then `cdate`.
- **Warming probes pass `count=False`.** `_warm_notes` checks `.cache/openreview/notes/`
  with `count=False` so warming never inflates `cache_hits` and never clobbers a
  richer cached note.
