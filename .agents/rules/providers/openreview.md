---
trigger: model_decision
description: OpenReview provider and parser contracts.
paths:
  - "src/academic_tools_mcp/providers/openreview.py"
  - "src/academic_tools_mcp/providers/openreview_parse.py"
---

# OpenReview

Anonymous forum search (`search_notes`), authenticated ID lookups (`get_note`),
authenticated PDF streaming (`download_pdf`), and forum reviews (`get_forum_reviews`).

- **Two API generations.** `api2.openreview.net` serves 2024+ venues (ICLR 2024+,
  COLM, TMLR) at `20 req/min`; legacy `api.openreview.net` serves pre-2024 venues
  (ICLR 2017–2023) at `5 req/min`. `search_notes` takes an explicit `api_version`
  (`"v2"` default) so a 2024+ miss never silently burns v1's 5 req/min budget.
  `get_note` checks v2 first and falls back to v1 on a definitive miss (404 or
  empty `notes: []`).
- **Always pass `source=forum` on search.** Without it, both v1 and v2 mix
  `Official_Review` and `Official_Comment` notes into results.
- **Per-request bearer auth.** `get_note` requires `OPENREVIEW_USERNAME` and
  `OPENREVIEW_PASSWORD`. Tokens are obtained via `POST /login` per API version
  under a per-version `asyncio.Lock`, refreshed 5 minutes before expiry (capped
  at OpenReview's 7-day ceiling), and re-logged-in once on HTTP 401. Tokens are
  passed per request (`headers={"Authorization": ...}`) so `net/clients.py`'s
  static client headers stay untouched. Missing or rejected credentials return
  `retryable: False` and are never cached (nor marked `not_found`).
- **Case-sensitive IDs, never bare.** `is_openreview_id` accepts `openreview:<id>`
  and `openreview.net/{forum,pdf}?id=<id>` only, preserving ID case in
  `canonical_key` (e.g. `"sGpCzsfd1K"`). Bare strings are never claimed so
  freeform `import_paper` labels stay safe.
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
