# academic-tools-mcp

[![CI](https://github.com/hunter-heidenreich/academic-tools-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/hunter-heidenreich/academic-tools-mcp/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An [MCP](https://modelcontextprotocol.io/) server that gives LLM agents lean, focused tools for working with academic papers. Built on [FastMCP](https://github.com/jlowin/fastmcp).

Look up paper metadata, authors, abstracts, citations, and BibTeX entries. Download and read full papers section-by-section (with fast HTML/JATS paths for arXiv, bioRxiv, and Europe PMC). Explore reference and citation graphs. Find code, benchmark results, and leaderboards on Papers with Code. Cross-reference with Wikipedia.

**Contents:** [Quickstart](#quickstart) · [Data Sources](#data-sources) · [Tools](#tools) · [Configuration](#configuration) · [PDF Pipeline](#pdf-pipeline) · [Caching](#caching) · [Known upstream limitations](#known-upstream-limitations) · [Development](#development) · [Architecture](#architecture)

---

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). No API keys are required to get started.

```bash
git clone https://github.com/hunter-heidenreich/academic-tools-mcp.git
cd academic-tools-mcp
uv sync
cp .env.example .env   # optional — unlocks higher rate limits & PDF converter settings
```

### Connect to an MCP client

Add to your MCP config (e.g. `.mcp.json` or your MCP client config):

```json
{
  "mcpServers": {
    "academic-tools": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/academic-tools-mcp", "python", "-m", "academic_tools_mcp.server"]
    }
  }
}
```

### Run standalone or via FastMCP CLI

```bash
uv run python -m academic_tools_mcp.server
# or:
uv run fastmcp run src/academic_tools_mcp/server.py:mcp
```

---

## Data Sources

| Provider | What it provides | Auth required |
|----------|-----------------|---------------|
| [OpenAlex](https://openalex.org/) | Paper metadata, authors, institutions, abstracts, topics, citations, BibTeX | Optional API key (free, raises the credit budget 10×) |
| [arXiv](https://arxiv.org/) | Preprint metadata, authors, abstracts, BibTeX, license and revision history, PDF download, HTML full text | None |
| [bioRxiv/medRxiv](https://www.biorxiv.org/) | Preprint metadata, authors, abstracts, journal version, funders, revision history, BibTeX, PDF download, JATS XML full text | None |
| [ACL Anthology](https://aclanthology.org/) | Metadata, authors, abstracts, BibTeX and PDF download for ACL venue papers | None |
| [Crossref](https://www.crossref.org/) | Reference lists, retraction and correction notices, title search / DOI discovery | Optional email (for polite pool) |
| [OpenCitations](https://opencitations.net/) | Reference and citation links with cross-referenced IDs | Optional access token (free, usage statistics only) |
| [Wikipedia](https://www.wikipedia.org/) | Full-text article search, summaries, Wikidata QIDs | Optional email (for User-Agent) |
| [Papers with Code](https://paperswithcode.co/) | Code repositories, tasks, methods, benchmark results and leaderboards, Hugging Face links (arXiv papers) | None |
| [Europe PMC](https://europepmc.org/) | Open-access PubMed Central JATS XML full text for biomedical papers | None |
| [OpenReview](https://openreview.net/) | Anonymous forum search across API v2 (2024+ venues: ICLR, COLM, TMLR) and v1 (pre-2024 venues) for venue confirmation, forum IDs, and verbatim BibTeX | None |
| [PMLR](https://proceedings.mlr.press/) | ICML, AISTATS, COLT, CoRL, CHIL proceedings: metadata, authors, abstracts, verbatim BibTeX, volume search, and open-access PDFs | None |
| [NeurIPS](https://proceedings.neurips.cc/) | NeurIPS proceedings (1987–present): metadata, authors, abstracts, verbatim BibTeX, annual index search, and camera-ready PDFs | None |

All API responses are cached locally. Multiple tool calls for the same paper = one API hit. Concurrent calls for the same paper are coalesced into a single fetch (request single-flight), transient failures (5xx, 429, timeouts) get one transparent retry honouring `Retry-After`, and definitive 404s are negative-cached (24h; 1h for arXiv/bioRxiv, whose identifiers go live mid-session) so retry-happy agents don't burn rate budget on guaranteed misses.

---

## Tools

### Papers (unified, auto-routed)

| Tool | Description |
|------|-------------|
| `get_paper_metadata` | Title, dates, venue / categories, identifiers, citation count — shape varies by `_source`. Optional `follow_published=True` auto-chains a bioRxiv or arXiv preprint to its journal version on OpenAlex when one exists. |
| `get_papers_metadata` | Bulk metadata for many identifiers at once. *Uncached* OpenAlex DOIs, PMIDs, PMCIDs, and `W...` work IDs are chunked into batched `/works?filter=...` calls and uncached arXiv IDs into `id_list` calls — a cached one costs no request at all; bioRxiv / ACL Anthology fan out concurrently. Designed for reference-graph enrichment after `get_paper_references`. Cap 100 per call. |
| `get_paper_authors` | Author list with source-appropriate detail (affiliations, corresponding author, OpenAlex IDs) |
| `get_paper_abstract` | Plain text abstract |
| `get_paper_bibtex` | Ready-to-paste BibTeX entry |
| `get_paper_versions` | arXiv IDs and bioRxiv/medRxiv DOIs: license and every revision's date (plus submitter and size on arXiv, per-revision license on bioRxiv). The license decides whether a paper may be redistributed. |
| `get_paper_reviews` | OpenReview IDs (`openreview:<id>` or forum URL): venue decision, review scores (`rating`, `confidence`, `soundness`, `presentation`, `contribution`), and rebuttal/comment counts. Pass `include_text=True` to include full review prose and `meta_review`. Requires `OPENREVIEW_USERNAME` / `OPENREVIEW_PASSWORD`. |

Pass an arXiv ID, an ACL Anthology ID, an OpenReview ID (`openreview:<id>` or `openreview.net/forum?id=<id>`), any DOI, a PMID, a PMCID, or an OpenAlex work ID. Each response carries a `_source` field (`"arxiv"` / `"biorxiv"` / `"acl_anthology"` / `"openreview"` / `"openalex"`) so you know which provider answered and which fields to expect; `follow_published` adds `"openalex_via_biorxiv"` / `"openalex_via_arxiv"` when the chain reaches the journal version. arXiv IDs always route to arXiv; bioRxiv DOIs (`10.1101/...`) route to bioRxiv; ACL Anthology IDs, URLs and hosted DOIs route to the Anthology, keyed by Anthology ID; `openreview:<id>` and OpenReview forum/PDF URLs route to OpenReview, keyed by case-sensitive forum ID; everything else routes to OpenAlex.

All four unified paper tools take `fallback_crossref=True`. When OpenAlex returns a definitive 404 for a DOI — a paper published last week, indexed by Crossref and not yet by OpenAlex — the answer comes from Crossref instead, tagged `_source: "crossref"`. Off by default, and never triggered by a transient OpenAlex failure. What Crossref cannot supply is null rather than absent: no open-access fields, no OpenAlex author IDs or corresponding-author flag, and no abstract on the many records deposited without one. If Crossref itself fails transiently, the OpenAlex error carries `crossref_fallback_retryable: true`, so a retry is distinguishable from a paper neither index has.

arXiv and bioRxiv need no flag: a *transient* arXiv failure (e.g. HTTP 403/406 edge rejection or 5xx/network error) or bioRxiv failure is answered from OpenAlex, with `_source: "openalex"` and `arxiv_unavailable: true` / `biorxiv_unavailable: true`. A definitive miss or local backpressure never falls back; if OpenAlex also fails transiently, the error carries `openalex_fallback_retryable: true`.

A **PubMed ID** or **PMCID** works anywhere a DOI does — the paper tools, the PDF pipeline, the reference/citation graph, and Papers with Code. Spell a PMID as `pmid:20079334`, as a `pubmed.ncbi.nlm.nih.gov` URL, or as a bare 7–8 digit run; shorter runs need the `pmid:` prefix so a short freeform `import_paper` label keeps meaning what it did. Spell a PMCID as `PMC1762313` (any case), `pmc:`/`pmcid:`-prefixed, or an NCBI PMC / Europe PMC article URL. Both are traded for the paper's DOI (or OpenAlex work ID when DOI-less) via OpenAlex on first use and never become duplicate cache keys.

An **OpenAlex work ID** works the same way, and closes a dead end: `search_openalex` reports an `openalex_id` on every hit where a `doi` is often absent, and roughly 1.4% of OpenCitations graph rows carry one and no DOI. Spell it `W4312223440`, `openalex:`-prefixed, or as an `openalex.org` URL; a bare run under eight digits needs the prefix, so a short freeform `import_paper` label keeps meaning what it did. When the work has a DOI, the work ID trades for it on first use rather than becoming a second cache key; when OpenAlex indexes the work without a DOI, the paper, author, abstract, BibTeX and OA-download tools key on its canonical work ID (`w4312223440`), while the DOI-only reference/citation graph tools refuse it by name.

An arXiv ID is accepted in every spelling that names the same paper, so one paper never caches twice: bare (`2301.00001`, `2301.00001v2`, `hep-th/9901001`), arXiv's `arXiv:` "Cite as" prefix, an `abs`/`pdf`/`html` URL (any scheme or none, with or without a `www.`/`export.` host label), and arXiv's own DataCite DOI (`10.48550/arXiv.2301.00001`). The version suffix is part of the identity: `2301.00001` means "whatever is current" and `2301.00001v2` means that revision, and the two cache separately.

### Search & Discovery

| Tool | Description |
|------|-------------|
| `search_arxiv` | Search arXiv with field prefixes (`ti:`, `au:`, `abs:`, `cat:`), boolean operators and `submittedDate:[… TO …]` ranges; pages with `page`, sorts by relevance, submission or update date. arXiv serves only a query's first 10,000 results, so narrow the query rather than paging past them. |
| `search_openreview` | Anonymous search of OpenReview forum submissions (ICLR, COLM, TMLR, NeurIPS) with `field` (`all`/`title`/`authors`/`abstract`), explicit `api_version` (`v2` for 2024+ venues, `v1` for pre-2024), client-side DBLP mirror filtering (`include_dblp=False` default), and optional verbatim BibTeX (`include_bibtex=True`). |
| `search_pmlr` | Search papers inside a PMLR proceedings volume (ICML, AISTATS, COLT, CoRL, CHIL) by `volume` (e.g. `v235`) or `venue` + `year`; volume indexes cache 30 days (1 HTTP hit per volume). Chain hits as `pmlr:<pmlr_id>` into `get_paper_metadata`, `get_paper_bibtex`, or `download_pdf`. |
| `search_neurips` | Search papers inside a NeurIPS annual proceedings index (`year`, 1987–present); year indexes cache 30 days (1 HTTP hit per year). Chain hits as `neurips:<neurips_id>` into `get_paper_metadata`, `get_paper_bibtex`, or `download_pdf`. |
| `search_openalex` | Free-text search and structured filtering across all of OpenAlex (title, abstract, fulltext, plus `year` or `from_year`/`to_year`, `author_id`/ORCID, `is_oa`, `sort`, and `page`). Omit `query` with `author_id` to list an author's works at 1/10th the credit cost. Every hit surfaces `doi`, `openalex_id`, `pmid`, `pmcid`, and `arxiv_id` and warms the `get_paper_metadata` cache so follow-ups are free. Use `autocomplete_openalex` when you know an exact name |
| `autocomplete_openalex` | Match a name or title prefix to an OpenAlex ID, across works, authors, institutions or sources. Costs no credit budget, so reach for it when you know what something is called. Hits are *not* cached, so chaining one costs a request |

### Authors & Institutions

| Tool | Description |
|------|-------------|
| `search_authors` | Find an author by name. Returns the several records one name often matches, with h-index, works/citation counts and a current institution to tell them apart. Each hit warms the cache `get_author` reads, so the profile is free |
| `get_author` | Name, ORCID, institutions (current + historical with years), h-index, i10-index, works/citation counts, top topics |
| `get_institution` | Name, ROR, country, type, homepage, city/region, alternative names and acronyms, parent institutions, h-index, works/citation counts. Reached from `autocomplete_openalex`, which resolves an affiliation string to an ID |

`get_author` accepts OpenAlex author IDs (from `get_paper_authors` or `search_authors`) and ORCIDs in every spelling — bare, `orcid:`-prefixed, or an `orcid.org` URL — all of which resolve to one cached author.

`get_institution` accepts OpenAlex institution IDs and RORs on the same terms — bare, `ror:`-prefixed, or a `ror.org` URL. It resolves what an affiliation string *names*, not where an author worked when a given paper was written.

### PDF Pipeline & Local Corpus

| Tool | Description |
|------|-------------|
| `download_pdf` | Download and cache the PDF — auto-detects arXiv, ACL Anthology, bioRxiv/medRxiv, and OpenReview (`openreview:<id>`). Streams chunks to disk (peak memory = 64 KiB) and aborts mid-stream if the response would exceed `MAX_PDF_BYTES` (default 200 MB). Whenever it actually downloads (not on a cache hit), the cached markdown + section index are dropped automatically so the next `convert_paper` picks up the new bytes. Markdown you imported yourself, or converted from arXiv's HTML / bioRxiv or Europe PMC JATS, survives that; pass `force_refresh=True` to replace it too. |
| `convert_paper` | Convert a paper to markdown, parse into sections, and return `sections` and `total_approx_tokens`. arXiv papers use arXiv's HTML first, bioRxiv/medRxiv papers bioRxiv's JATS XML, and open-access PMC papers Europe PMC's JATS XML — seconds, no PDF needed. Otherwise it converts the downloaded PDF (slow: tens of minutes; `PDF_CONVERT_TIMEOUT` caps it at 30 min by default). The server runs at most one conversion at a time across all callers — a second concurrent caller gets `{busy: True, retryable: True, in_progress: {...}}` immediately rather than queueing |
| `get_paper_sections` | Section index with titles, sub-heading previews, token counts, and `conversion_mode` — what produced the markdown (`full` / `fast` / `html` / `jats` / `imported`) |
| `get_paper_section` | Markdown of a section (by index or title substring); truncated by default (16000 chars) |
| `get_paper_markdown` | Full converted markdown document (or a paged slice by `offset` and `max_chars`, default 100000 chars) for reading a paper in one call when `total_approx_tokens` fits your context |
| `get_paper_links` | Extract deduplicated HTTP(S) `/URI` link annotations (with page + anchor text) and page-1 plain-text URLs from a cached PDF; filters out DOI/arXiv citation links by default (`include_citations=False`). Useful when markdown conversion drops hyperlinks or footnotes. |
| `get_paper_page_text` | Layout-preserved raw text for a 1-based PDF page slice (`start_page..end_page`, max 10 pages per call) for verifying title-page affiliations, footnotes, or appendices that HTML/markdown conversions drop. |
| `render_paper_page` | Render one 1-based page of a cached PDF to a PNG image (`dpi` 72–300, default 150) for visually inspecting table bolding/underlines, figures, and bar-chart data labels. |
| `find_in_paper` | Substring (or whole-word) search inside one converted paper. Returns each hit's section + char offset + ~120-char snippet, and echoes `paper_identifier` in canonical form. Char offsets align with `get_paper_section`'s stripped text so you can chain straight to the surrounding context. |
| `search_cached_papers` | BM25 keyword search across **every** converted paper in the local cache. Answers "which paper mentioned X?"; pair it with `find_in_paper` for "where in that paper?". Papers the index could never use are reported separately as `unindexable`, each with a `canonical_id` you can hand straight to `find_in_paper`. |
| `list_cached_papers` | Paginated inventory of all downloaded PDFs and converted markdown in `.cache/` (also exposed as the `papers://cached` MCP JSON resource), with `conversion_mode`, `total_approx_tokens`, and total local disk usage (`total_disk_bytes`). |

`convert_paper(mode="fast")` runs a lightweight text-only extractor (`PDF_FAST_CONVERTER`, default `pdftotext`) outside the global conversion lock — seconds instead of minutes, but no tables, equations, figures, or real headings. Use it for triage; re-run in full mode when you need structure.

`download_pdf` natively handles arXiv, bioRxiv/medRxiv, ACL Anthology, and OpenReview (with `OPENREVIEW_USERNAME` / `OPENREVIEW_PASSWORD`). For any other publisher DOI it refuses by default rather than fetching arbitrary URLs; `download_pdf(doi, allow_oa_url=True)` opts into a narrow exception that fetches **only** the open-access PDF URL OpenAlex already surfaces for that work — never a caller-supplied URL.

Every tool above except `search_cached_papers` (which takes a query, not a paper) accepts any identifier — arXiv ID, DOI, or freeform label — and auto-routes to the correct provider's cache namespace. For papers not hosted on arXiv/ACL/bioRxiv, fetch the PDF yourself and hand it to `import_paper` — see [Manual import](#manual-import) below.

### References and Citations (DOI required)

| Tool | Description |
|------|-------------|
| `get_paper_references_count` | Survey outgoing-reference coverage across both Crossref and OpenCitations in one call — returns per-source counts so you can pick which to page through; a count marked `pageable: false` is real but has no rows behind it |
| `get_paper_references` | Paginated outgoing references. Default `source="auto"` surveys both Crossref and OpenCitations in parallel and pages from the better-covered one, biased toward Crossref for its richer per-entry metadata (OpenCitations wins only on a materially larger reference list); pass `source="crossref"` for structured metadata or `source="opencitations"` for broader DOI coverage to skip the survey |
| `get_paper_citations_count` | Survey incoming-citation coverage across OpenCitations and OpenAlex in one call — the cross-check that tells an OpenCitations zero from a genuinely uncited paper, and the only tool that answers when the citation list is too large to fetch |
| `get_paper_citations` | Paginated incoming citations: `source="opencitations"` (default) for DOI-to-DOI links, dates, and self-citation flags, or `source="openalex"` (sorted by `cited_by_count` or `publication_date`) for rich triage metadata, DOI-less OpenAlex work IDs, and landmark papers where OpenCitations 504s |
| `get_paper_updates` | Retraction and correction notices for a DOI, from Crossref and the Retraction Watch database, plus any preprint/published DOIs the publisher deposited. Free on a paper already in the Crossref cache |
| `search_crossref_by_title` | DOI discovery by bibliographic query (also works for bioRxiv papers); `max_results` widens the triage list up to Crossref's cap. Each hit warms the Crossref works cache, so a follow-up `get_paper_references(doi, source="crossref")` is free |

For citations, follow the **count-then-page** pattern: call `get_paper_citations_count` first to see the total, then page through with `page` and `page_size`. For references the `source="auto"` default does the survey for you on the first call. Paginated responses include `_source` and `has_more` so agents know which shape to expect and when to stop, and echo `doi` in canonical form so every spelling of one paper correlates to a single value across calls. This prevents token blowouts on papers with long bibliographies or many citations.

**Source trade-off for references**: Crossref returns structured reference metadata (author, title, year, journal, DOI) when publishers deposit it; quality varies. OpenCitations aggregates from Crossref, PubMed, DataCite, OpenAIRE, and JaLC — it may have entries Crossref lacks, but returns DOI-to-DOI links only (no bibliographic metadata).

### Manual import

| Tool | Description |
|------|-------------|
| `import_paper` | Import a local `.pdf` (e.g. from Zotero or a file you downloaded) or pre-converted `.md`/`.markdown` with a user-supplied identifier. File type is detected by extension. |

For PDFs outside arXiv/bioRxiv/ACL, fetch the file yourself (browser, `curl`, publisher portal, institutional proxy) and then call `import_paper` — the server deliberately does not download arbitrary URLs.

After importing a PDF, use the unified pipeline tools (`convert_paper` → `get_paper_section` or `get_paper_markdown`) with the same identifier. Markdown imports skip the conversion step and go straight to `get_paper_sections` / `get_paper_section` / `get_paper_markdown`.

**Provider-aware routing**: if the identifier is an arXiv ID, bioRxiv DOI, or ACL Anthology ID, URL or DOI, the file is stored in that provider's cache namespace automatically. A subsequent `download_pdf("2301.00001")` will find an already-imported PDF — no duplicates.

### Papers with Code

| Tool | Description |
|------|-------------|
| `get_paper_code` | Linked repositories (official first, then by stars, plus the total count), project pages, Hugging Face artifacts |
| `get_paper_catalog` | Tasks, methods, introduced benchmarks and frameworks, best leaderboard ranks, predecessor and successor papers, organizations, a machine-generated TL;DR, authors' Hugging Face accounts |
| `get_paper_evaluations` | Every benchmark result a paper reports (model, metrics, rank, parameter count, open or closed), paged |
| `get_pwc_task` | A task by slug, display name or ID, with paper, benchmark and evaluation counts |
| `get_benchmark_leaderboard` | A benchmark's details (license, modalities, introducing paper) and its leaderboard, best rank first; optionally open models only |
| `search_paperswithcode` | Keyword search, optionally limited to official code or a date range |

The paper tools take an arXiv ID in any spelling, or a DOI, PMID, PMCID, or OpenAlex work ID (automatically resolved to its arXiv ID via OpenAlex when OpenAlex records one). `get_paper_code` and `get_paper_catalog` share one cached record, so calling both costs one request.

**Rate limits are treated as hard.** Requests go out one at a time at no more than 90% of the documented sustained rates, never using the burst allowance. Nothing is retried automatically or paged on the agent's behalf. After a 429, every Papers with Code call returns `{error, retryable, quota_exhausted, retry_after_seconds}` without a request until `Retry-After` passes.

### Wikipedia

| Tool | Description |
|------|-------------|
| `search_wikipedia` | Full-text search of article content, not just titles; hits carry a plain-text `snippet`, and `did_you_mean` returns Wikipedia's spelling correction when a query finds nothing |
| `get_wikipedia_summary` | Title, redirect-resolved `canonical_title`, description, extract, URL, page type (`standard` / `disambiguation`), `pageid`, `revision` + `timestamp` and a `permalink` pinning them, and `wikibase_item` — the Wikidata QID that chains on to ORCID and ROR; errors with `not_found` if the page doesn't exist |

---

## Configuration

All configuration is via environment variables in `.env`. Nothing is required to get started, but some variables unlock higher rate limits.

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENALEX_API_KEY` | No | Free API key from [openalex.org](https://openalex.org/settings/api). OpenAlex meters a credit budget per ~24h window; a key raises it 10× (measured 1000 → 10000). `OPENALEX_MAILTO` does not raise it |
| `OPENALEX_MAILTO` | No | Your email, appended to the OpenAlex User-Agent. Buys no rate tier: OpenAlex abolished the polite pool and the `mailto` parameter in Feb 2026 and meters by key. It leaves an operator reachable, which OpenAlex still asks for. |
| `CROSSREF_MAILTO` | No | Your email — joins the Crossref [polite pool](https://www.crossref.org/documentation/retrieve-metadata/rest-api/), raising the rate limit to 10 req/sec singles / 3 search / 3 concurrent, from 5 / 1 / 1. Sent in the `User-Agent` and as a `mailto` parameter, since Crossref meters the pool by address. The client starts at the public rate and speeds up only once a response confirms it, so a typo costs throughput rather than earning a 429. |
| `OPENCITATIONS_ACCESS_TOKEN` | No | Free token from [opencitations.net](https://opencitations.net/accesstoken), sent in the `authorization` header. Buys no rate tier — OpenCitations issues it to count unique users — but those counts are how the project evidences its own relevance. A token it rejects 403s every request, so leave it blank rather than guessing; the error then names this variable. |
| `OPENCITATIONS_MAILTO` | No | Your email, appended to the OpenCitations User-Agent. Buys no rate tier either; it leaves an operator reachable. |
| `ARXIV_MAILTO` | No | Your email, appended to the arXiv User-Agent. A descriptive agent is sent either way — arXiv's edge throttles generic library agents far harder. |
| `WIKIPEDIA_MAILTO` | No | Your email, appended to the Wikipedia User-Agent. A descriptive agent is sent either way, which is what matters: [Wikimedia](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits) caps an unidentified client at 10 req/min against 200 with a compliant one. |
| `OPENREVIEW_MAILTO` | No | Your email, appended to the OpenReview User-Agent. |
| `OPENREVIEW_USERNAME` | No | Free OpenReview account email/username for authenticated ID-based note lookups (anonymous `search_openreview` needs no credentials). |
| `OPENREVIEW_PASSWORD` | No | OpenReview account password paired with `OPENREVIEW_USERNAME` (username/password only; interactive MFA is not supported). |
| `CACHE_DIR` | No | Where the on-disk cache lives (default: `.cache/` beside the project). Set it when running from an installed wheel. |
| `ACADEMIC_TOOLS_ENV_FILE` | No | Explicit path to the `.env` to load. Authoritative: when set it is the *only* candidate, so a path that isn't there means no `.env` rather than a silent fallback to another file. |
| `MAX_PDF_BYTES` | No | Cap on a single PDF download (default `200000000` ≈ 200 MB). `none` / `off` / `disabled` / `0` disables; any other unparseable value (including a negative one) falls back to the default. |
| `IMPORT_ALLOWED_DIRS` | No | `os.pathsep`-separated allowlist of directories `import_paper` may read from (e.g. `~/Downloads:~/Zotero/storage`). Unset allows any local path; symlinks are resolved before checking. |
| `PDF_CONVERTER` | No | PDF-to-markdown backend: `mineru` (default), `marker`, or a custom command (see [PDF Pipeline](#pdf-pipeline)) |
| `PDF_CONVERTER_VENV` | No | Path to a virtualenv to activate before running the converter (e.g. `~/.venvs/mineru`) |
| `PDF_CONVERT_TIMEOUT` | No | Hard timeout for a single PDF→markdown conversion in seconds (default `1800` = 30 min). Set to `none` / `off` / `disabled` / `0`, or any value `<= 0`, to disable. Unparseable or non-finite falls back to the default. |
| `PDF_FAST_CONVERTER` | No | Backend for `convert_paper(mode="fast")`: `pdftotext` (default, needs poppler-utils), `pymupdf` (needs the `fast` extra), or a custom command |
| `PDF_FAST_CONVERT_TIMEOUT` | No | Hard timeout for a fast extraction in seconds (default `120`). Same disable rules as `PDF_CONVERT_TIMEOUT`. |
| `DISABLED_TOOL_GROUPS` | No | Comma-separated tool groups to disable at startup (`paper`, `pipeline`, `graph`, `search`, `wikipedia`, `paperswithcode`) to shrink the MCP tool catalog and prompt token footprint. Read at import — needs a restart. |
| `DEBUG_REQUESTS` | No | `1` logs every throttled GET to **stderr** (never stdout — that's the JSON-RPC stream). Re-read per call, so it can be flipped without a restart. |
| `ENABLE_DEBUG_TOOLS` | No | `1` registers a `get_server_stats` tool exposing per-provider counters and the `.env` that won at import. Off by default so agents don't see operational data. Read at import — needs a restart. |

Setting `ACADEMIC_TOOLS_ENV_FILE` makes that file the only candidate. Otherwise `.env` is looked for in order: the project root (source checkouts), `$PWD/.env`, then `$XDG_CONFIG_HOME/academic-tools-mcp/.env` (falling back to `~/.config`). Real environment variables always win over the file, and a file that is unreadable or isn't UTF-8 is skipped rather than fatal.

Every value has its surrounding whitespace stripped, and one that is left empty reads as unset — a trailing space in a `.env` line is a typo, not a setting. Whitespace *inside* a value (a converter command template, a path) is preserved.

---

## PDF Pipeline

The PDF-to-markdown pipeline converts downloaded PDFs into section-level markdown that agents can read piece by piece, avoiding token blowouts from dumping entire papers into context.

**arXiv papers skip the converter when they can.** `convert_paper` first fetches arXiv's LaTeXML rendering (`arxiv.org/html/<id>`) and turns it into markdown in-process: sections as headings, equations as their LaTeX source, tables as pipe tables, captions kept and images dropped. It records `conversion_mode: "html"`, and a later PDF download leaves that markdown in place. Only papers without a rendering go through the converter below.

**bioRxiv/medRxiv papers do the same with bioRxiv's JATS XML** (the record's `jatsxml`), recorded as `conversion_mode: "jats"`. Most tables and many equations ship as images, which JATS carries only as captions — convert the PDF when you need them.

**Open-access PubMed Central (PMC) papers also use JATS XML via Europe PMC.** When `convert_paper` is called for a DOI, PMID, PMCID, or OpenAlex work ID with no cached PDF, it checks OpenAlex's `ids.pmcid` and fetches the open-access JATS XML from Europe PMC (`conversion_mode: "jats"`), falling back to the PDF path if the paper has no PMCID or is not in the PMC Open Access subset.

The pipeline is **converter-agnostic**. Set `PDF_CONVERTER` in `.env` to choose your backend:

```bash
# Named backends
PDF_CONVERTER=mineru          # default — https://github.com/opendatalab/MinerU
PDF_CONVERTER=marker          # https://github.com/datalab-to/marker

# Custom command template. Placeholders: {input} (the PDF), {output_dir}
# (where to write markdown), {python} (this server's own interpreter).
# Use them BARE — the values are substituted already shell-quoted, so
# wrapping one in quotes yourself breaks every path with a space in it.
PDF_CONVERTER=my-tool --in {input} --out {output_dir}
PDF_CONVERTER={python} -m my_tool {input} {output_dir}
```

If your converter lives in a virtualenv, set `PDF_CONVERTER_VENV`:

```bash
PDF_CONVERTER_VENV=~/.venvs/mineru
```

The converter must accept a PDF input path and an output directory, and produce one or more `.md` files in that directory. The pipeline picks one deterministically: a file named after the PDF beats any other `.md`, and within each of those two passes the shallowest path wins, then alphabetical order. (MinerU's `<stem>/{auto,ocr,txt}/<stem>.md` layout therefore resolves to `auto`.)

`PDF_FAST_CONVERTER` takes the same `{input}` / `{python}` placeholders, under the same bare-placeholder rule. It has no `{output_dir}`: a fast backend must write the extracted text to **stdout** and its diagnostics to stderr.

**Note:** PDF converters are external tools with their own licenses. [MinerU](https://github.com/opendatalab/MinerU) is AGPL-3.0; [Marker](https://github.com/datalab-to/marker) is GPL. This project invokes them as CLI subprocesses and does not link or import their code. The PDF pipeline is entirely optional — all metadata, BibTeX, and citation tools work without it.

### Installing MinerU (example setup)

```bash
python -m venv ~/.venvs/mineru
source ~/.venvs/mineru/bin/activate
pip install mineru
```

Then in `.env`:

```bash
PDF_CONVERTER=mineru
PDF_CONVERTER_VENV=~/.venvs/mineru
```

---

## Caching

API responses and downloaded files are cached under `.cache/`:

```
.cache/
  openalex/works/          # OpenAlex work objects (JSON)
  openalex/authors/        # OpenAlex author objects (JSON)
  openalex/institutions/   # OpenAlex institution objects (JSON)
  openalex/pmids/          # PMID -> DOI / OpenAlex ID mappings (JSON)
  openalex/pmcids/         # PMCID -> DOI / OpenAlex ID mappings (JSON)
  openalex/work_ids/       # OpenAlex work ID -> DOI / OpenAlex ID mappings (JSON)
  arxiv/papers/            # arXiv paper entries (JSON)
  arxiv/pdfs/              # Downloaded PDFs
  arxiv/markdown/          # Converted markdown
  arxiv/sections/          # Section indices (JSON)
  biorxiv/papers/          # bioRxiv paper entries (JSON)
  biorxiv/pubs/            # Journal versions (JSON)
  biorxiv/pdfs/            # Downloaded PDFs
  biorxiv/markdown/        # Converted markdown
  biorxiv/sections/        # Section indices (JSON)
  acl_anthology/pdfs/      # Downloaded PDFs
  acl_anthology/markdown/  # Converted markdown
  acl_anthology/sections/  # Section indices (JSON)
  crossref/works/          # Crossref work objects (JSON)
  opencitations/references/# OpenCitations reference lists (JSON)
  opencitations/citations/ # OpenCitations citation lists (JSON)
  opencitations/reference-count/ # Reference tallies (JSON, the fallback endpoint)
  opencitations/citation-count/  # Citation tallies (JSON, the fallback endpoint)
  wikipedia/summaries/     # Wikipedia page summaries (JSON)
  paperswithcode/papers/   # Papers with Code catalog records (JSON)
  paperswithcode/evaluations/  # Evaluation / leaderboard pages (JSON)
  paperswithcode/tasks/    # Tasks (JSON)
  paperswithcode/datasets/ # Benchmarks (JSON)
  paperswithcode/searches/ # Search result pages (JSON)
  openreview/searches/     # OpenReview search result pages (JSON)
  openreview/notes/        # Warmed/fetched OpenReview forum notes (JSON)
  openreview/reviews/      # OpenReview forum decisions & reviews (JSON)
  openreview/pdfs/         # Downloaded OpenReview PDFs
  <namespace>/downloads/_neg/  # Definitive PDF-download failures (TTL below)
  oa_download/downloads/   # Open-access fetch bookkeeping (the PDF itself is
                           #   filed under the routed provider's namespace)
  manual/pdfs/             # Manually imported PDFs
  manual/markdown/         # Converted markdown
  manual/sections/         # Section indices (JSON)
  __search_index__/        # SQLite FTS5 index behind search_cached_papers
```

Cache keys are SHA-256 hashes of canonical identifiers. Writes are atomic (temp file + `os.replace`) so a crash mid-write can't leave a corrupt entry; corrupt entries from earlier versions self-heal on read. A write the filesystem refuses — a full disk, a read-only `CACHE_DIR` — is reported as an error rather than raised, and counted as `cache_write_failures` in `get_server_stats`.

`CACHE_DIR` is best pointed at a POSIX filesystem. On one without hard links (exFAT, some network mounts) the startup sweep that renames artifacts written under older filename rules is skipped rather than run unsafely, so those files keep their old names and are re-downloaded once if they're ever asked for.

**Positive entries expire per provider**, so a long session doesn't serve stale data:

| Provider | Positive TTL | Negative TTL | Why |
|----------|--------------|--------------|-----|
| arxiv | 14d | 1h | New versions land under a new key; preprint IDs go live mid-session. |
| arxiv (versions) | 1d | 1h | The revision history changes exactly when a new version lands. |
| biorxiv | 7d | 1h | `published_doi` appears asynchronously once a preprint is published. |
| biorxiv (pubs) | 7d | 1h | A preprint can gain a journal link any day. |
| openalex (works, authors, institutions, pmids, pmcids, work_ids) | 30d | 24h | Citation counts, topics, h-index all drift. |
| crossref | 30d | 24h | Reference lists grow as publishers re-deposit metadata. |
| opencitations | 7d | 24h | The citation graph grows continuously. |
| wikipedia | 30d | 24h | Articles change as they're edited. |
| paperswithcode (papers, evaluations, datasets) | 7d | 24h | Repository stars drift; leaderboards gain rows. |
| paperswithcode (tasks) | 30d | 24h | The taxonomy is curated and slow-moving. |
| paperswithcode (searches) | 1d | 24h | Results reorder as papers are ingested. |
| openreview (searches / warmed notes) | 1d / 7d | 24h | Venues release decisions asynchronously; warmed notes stay reusable. |
| acl_anthology | 7d | 24h (1h for a paper missing from its collection) | Collection files change only through corrections. |

**arXiv HTML renderings** that don't exist are negative-cached for 1h under an `html` entity, **bioRxiv JATS files** for 1h under `biorxiv`'s `jats` entity, and **Europe PMC JATS files** for 24h under `pmc`'s `jats` entity; the markup itself is not cached, only the markdown made from it.

**PDF downloads** negative-cache definitive failures too, under a `downloads` entity in each provider's namespace: arxiv / biorxiv 1h (they render PDFs lazily, so a just-announced paper's PDF can 404 for minutes), acl_anthology and the open-access path 24h (static files — a 404 means a wrong ID or a closed-access paper). The PDF itself never expires.

Eviction is mtime-based and self-healing: an over-age entry is unlinked on read, and a startup sweep prunes any positive entry past the 30-day ceiling alongside expired negative entries and stale `.tmp` files. **Negative entries** (definitive 404s) live in a sibling `_neg/` subdirectory so a known-bad identifier doesn't burn rate budget on every retry, while a newly-registered DOI still surfaces within the TTL. `force_refresh=True` drops both halves and re-fetches.

Downloaded PDFs, converted markdown, and section indices have **no** expiry — they're derived from bytes that don't change. `.cache/` has no byte-size cap; prune downloaded PDFs/markdown by hand if it gets large.

---

## Known upstream limitations

These are properties of the upstream providers rather than of this server, which does not attempt to paper over them. Treat them as caveats when citing a result.

- **Diacritics are dropped or mangled** in OpenAlex author names (`Alan Aspuru-Guzik` for `Alán Aspuru-Guzik`). Verify spellings against the publisher's page before quoting a name.
- **Affiliations are current, not paper-time.** OpenAlex reports where an author works *now*, not where they were when the paper was published — the gap widens for older papers.
- **OpenAlex meters credits, not requests.** Measured: metadata lookups and `autocomplete_openalex` cost nothing, a batched `get_papers_metadata` call costs 1, and `search_openalex` / `search_authors` cost 10 each, against 1000/day anonymous and 10× that with a free `OPENALEX_API_KEY`. So lookups are effectively unlimited and searches are not — roughly 100 a day without a key.
- **A zero from OpenCitations is not a claim of absence.** OpenCitations answers a DOI it has never indexed and a DOI it indexed with zero edges identically — an empty list — so `get_paper_references(source="opencitations")` and `get_paper_citations` returning `total: 0` mean "no edges in this index", not "this paper has no references or citations". Cross-check against Crossref for references (`get_paper_references_count` reports both) and against OpenAlex for citations (`get_paper_citations_count` reports both).
- **OpenCitations cannot answer for the most-cited papers.** It times out or returns HTTP 504 on works with tens of thousands of citations — measured, `10.1038/nature14539` 504s after 280s on even its cheap count endpoint — so `get_paper_citations` errors for them. The `_count` tools fall back to a tally-only endpoint and flag it `pageable: false`, on the source row and beside `get_paper_citations_count`'s top-level `count`: the count is real, the edge list is not available at all. Take the magnitude from OpenAlex, and the references from the paper's own bibliography.
- **Papers with Code is a public beta with a per-IP rate limit** (120 req/min, 60 for list and search) and no uptime promise. Your browser and scripts share that limit, so browsing it heavily while an agent runs can still trigger a 429. Upstream indexes arXiv IDs only (DOIs, PMIDs, PMCIDs, and OpenAlex work IDs passed to the paper tools are resolved to their arXiv ID via OpenAlex first), stops search at page 100, and fills the `hf_models` / `hf_datasets` / `hf_spaces` URL lists only for papers not from arXiv. Repository links, `is_official` and leaderboard rows are community-curated: cite a result's source paper, not the leaderboard.
- **A Wikipedia summary is the lead extract, not the article, and English only.** It situates a concept or a person; it is not a source, and the server queries `en.wikipedia.org` alone, so a topic covered better in another language reads as thinly covered. A disambiguation page returns an empty `extract` deliberately — its own lead describes one candidate meaning and would be miscited as the article's. Cite the `permalink`, which pins the `revision` read: the plain `url` is whatever the article later becomes, and on a contested topic that is not what you read.
- **arXiv records almost no affiliations.** Neither its API nor its OAI-PMH record carries them for most papers, so `get_paper_authors` on an arXiv ID usually lists names only. Chain to the journal version with `follow_published=True`, or look the author up with `search_authors` / `get_author`, keeping in mind that OpenAlex's affiliations are current rather than paper-time.
- **ACL Anthology papers without a DOI have no reference or citation graph**, and a just-minted hosted DOI (`10.1162/tacl…`) answers from OpenAlex until the weekly index refresh.
- **arXiv refuses a request with HTTP 406 and an empty body, not a "no such paper".** Its metadata API answers an identifier it will not resolve — `2301.99999`, or a typo — this way, and does the same for some field-prefixed search queries and for any request following too closely behind an earlier rejection. The server reports it as a transient failure and re-requests rather than recording the paper as absent, because the one status covers both cases: if `get_paper_metadata` returns it for an ID you believe in, wait and retry before concluding the paper is gone. The PDF and HTML hosts ride a different edge and keep serving throughout, so `download_pdf` falls back to them when only the metadata call was refused.
- **Not every arXiv paper has an HTML rendering.** arXiv renders LaTeX source with LaTeXML; a paper submitted as PDF only, or whose conversion failed, has none, and `convert_paper` then needs the PDF. The rendering itself can lose content LaTeXML could not parse — an undefined macro, a complex table, a figure drawn in TikZ.
- **bioRxiv has outages and bot protection.** Its `/details` API has served empty responses for every query; bioRxiv DOIs then answer from OpenAlex, without `published_doi` or corresponding-author fields. Its PDF hosts sit behind Cloudflare; when `download_pdf` is refused, fetch the PDF in a browser and use `import_paper`.
- **A `retracted: false` from `get_paper_updates` is not a clean bill of health.** Crossref answers a DOI nobody has deposited a notice against and a sound paper identically, so it clears a citation rather than certifying one. The flag covers the whole withdrawing class (`retraction`, `partial_retraction`, `withdrawal`, `removal`); an amending notice — a correction, an erratum, an expression of concern — is reported in `updates` without setting it, so read the list rather than the boolean. Its `relations` field is `{}` for most papers — `is-preprint-of` / `has-preprint` depend on thin publisher deposit — so an absent relation is not a claim that no preprint exists.
- **Preprint and published author lists diverge.** arXiv and the published DOI can list different author sets for the same work. `get_paper_metadata(identifier, follow_published=True)` chains a bioRxiv or arXiv preprint to its journal version — arXiv's only when the authors recorded that DOI — but only once OpenAlex has indexed that version; until then the response carries `followed_published: false` so you can tell you are looking at preprint-era metadata.

---

## Development

```bash
uv sync --all-extras                      # Install dev + optional [fast] dependencies
uv run pytest -q                          # Run offline unit/contract/property suite
uv run pytest tests/test_bibtex.py -v     # Run one test file
uv run pytest -k "test_particle" -v       # Run tests matching a pattern
uv run pytest -m live -v                  # Opt-in live-upstream smoke tests (all 9 providers)

# Lint, format, and strict type-check (as CI runs them)
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy

# Coverage (CI gates at 90%; omitted from `addopts` so single-file runs work)
uv run pytest -q --cov=academic_tools_mcp --cov-report=term-missing --cov-fail-under=90
```

## Architecture

```
server.py            thin entry: imports tools to register @mcp.tool handlers,
  │                  gates DISABLED_TOOL_GROUPS and the optional debug tool
  │
  ├── app.py           FastMCP instance, lifespan, shared Annotated param types
  ├── routing.py       identifier dispatch + cache-target resolution
  ├── imports.py       local PDF/markdown import + cache-stem migrations
  ├── openaccess.py    gated open-access PDF fetch for generic DOIs
  ├── corpus.py        BM25 over cached markdown (SQLite FTS5)
  ├── bibtex.py        BibTeX generation
  ├── fast_extract.py  bundled pymupdf text extractor (a `python -m` target)
  │
  ├── tools/         35 @mcp.tool functions (+ papers://cached resource), split by job
  │                    paper.py          metadata / authors / abstract / bibtex / versions / updates
  │                    formatting.py     provider metadata + author payload formatters
  │                    pipeline.py       download → convert → sections → section / markdown / list
  │                    graph.py          references and citations
  │                    search.py         arXiv / OpenAlex / Crossref / local corpus
  │                    wikipedia.py      Wikipedia search + summary
  │                    paperswithcode.py Papers with Code: code, tasks, leaderboards
  │
  ├── providers/     ten API clients + shared fetch/parse companions
  │                    fetch.py          shared cached JSON / markup / batch helpers
  │                    openalex.py       arxiv.py        biorxiv.py    crossref.py
  │                    openalex_parse.py arxiv_parse.py                crossref_parse.py
  │                    opencitations.py  wikipedia.py    acl.py        paperswithcode.py
  │                    pmc.py            openreview.py   openreview_parse.py
  │
  ├── papers/        PDF / HTML / JATS → markdown → sections
  │                    sections.py  markdown structure + search
  │                    blocks.py    block-level markdown splitters + math/table guards
  │                    index.py     the section index + its lock
  │                    convert.py   converter subprocess + gate
  │                    latexml.py   arXiv LaTeXML HTML → markdown
  │                    jats.py      bioRxiv + Europe PMC JATS XML → markdown
  │
  ├── download/      getting PDF bytes onto disk
  │                    streaming.py   streaming download + byte cap + cached PDF helper
  │                    protocol.py    cached-download single-flight protocol
  │                    artifact.py    PDF artifact path + header checks
  │
  ├── net/           the outbound network edge
  │                    http.py      retry honouring Retry-After, structured errors
  │                    throttle.py  burst cap → concurrency cap → inter-start gap
  │                    clients.py   per-provider pooled httpx.AsyncClient
  │                    stats.py     per-provider counters, DEBUG_REQUESTS logging
  │
  ├── store/         the on-disk cache (every API client routes through this)
  │                    cache.py         atomic file cache, TTLs, negative cache
  │                    atomic.py        temp-file + os.replace, the one write seam
  │                    singleflight.py  same-key callers coalesce to one fetch
  │                    stems.py         artifact naming — one sanitizer, every path
  │
  └── util/          leaf helpers — every module here imports nothing else
                       config.py     .env + environment resolution
                       doinorm.py    DOI normalization — one home, every caller
                       orcidnorm.py  ORCID normalization — one home, every caller
                       jsonshape.py  untyped-JSON shape guards (int/float/str/dict/list)
                       textnorm.py   diacritic folding + maps back to original offsets
                       useragent.py  the outbound User-Agent — one home, every client
```

**Key design decisions:**

- **Lean responses.** Tools return only what's needed — not the full API response. An agent calling `get_paper_authors` doesn't get flooded with unrelated metadata.
- **One tool per job, auto-routed.** The four core paper tools (`get_paper_metadata`, `get_paper_authors`, `get_paper_abstract`, `get_paper_bibtex`) dispatch on identifier shape rather than forcing the agent to pick between arXiv/bioRxiv/OpenAlex families. Provider-native fields are preserved and tagged with `_source`.
- **Batch where it matters.** `get_papers_metadata` collapses N parallel singletons into batched `/works?filter=doi:...|...` calls over the OpenAlex DOIs/PMIDs/PMCIDs/work IDs that actually miss the cache, and batched `id_list` calls over the arXiv IDs that miss, plus concurrent fan-out for bioRxiv — designed for reference-graph enrichment.
- **One API hit per entity.** All tools for a given DOI share one cached response. Concurrent same-key callers are coalesced by single-flight to one fetch.
- **Per-provider concurrency, and per-host pacing where the host isn't fixed.** Each provider has its own concurrency cap (arxiv=1, per its single-connection rule; openalex=4; crossref resolved from config, see above) — multiple GETs run in flight up to the cap while a brief gap-lock enforces inter-start spacing. The open-access download path is the one client whose URLs are publisher CDNs rather than a single API, so it paces at 1 request/second **per host**: a reference walk through one journal resolves many DOIs to the same domain, and a global gap would either under-pace that or needlessly throttle unrelated publishers.
- **Persistent connections, transparent retries.** Each provider holds one pooled `httpx.AsyncClient` so TCP+TLS handshakes are reused. Transient failures (5xx, 429, timeouts, network errors) get one in-process retry honouring `Retry-After` in either form RFC 9110 permits — delay-seconds or HTTP-date — capped at 10 minutes, before surfacing to the agent. arXiv retries twice instead of once: its edge returns 429/503 with no `Retry-After`, and a single retry tends to land in the same cooldown.
- **A 429 locks the provider out.** When a provider without `X-RateLimit-*` headers answers 429 with `Retry-After`, every later call to it is refused locally until that time, instead of adding requests to the cooldown. Papers with Code, whose per-IP limit your browser shares, also gets no automatic retry.
- **Burst caps with structured backpressure.** Each provider refuses to queue more than a few concurrent callers (5 for most, 3 for Papers with Code) behind its rate-limit gap. The next one gets `{error, retryable: True, backpressure: True}` immediately so the agent learns to slow down rather than waiting silently.
- **Transient failures are flagged, not just described.** Every 429, 5xx, timeout and network error carries `retryable: True`, and `retry_after_seconds` whenever the server advertises `Retry-After` (either RFC 9110 form), so an agent can branch and pick a wait interval without parsing the message string.
- **Negative caching for definitive 404s.** Known-bad identifiers are cached (24h; 1h for arXiv/bioRxiv) so retries don't burn rate budget — for PDF downloads as well as metadata, so a paper whose PDF 404s doesn't re-hit the upstream on every call. Transient errors are **not** cached: the classifier is an allowlist keyed on an explicit `retryable: False`, because an unclassified failure (a paywalled 403, say) carries no flag either way and a "not marked retryable" test would cache it for the full TTL.
- **The rate we take follows the identity the server confirms it received.** Crossref publishes two service tiers and stamps every response with the one that served it; the client starts at the public rate regardless of configuration and widens only on that stamp, so an address that never arrived costs throughput instead of drawing a sustained 429. Every provider sends a descriptive `User-Agent` naming the project and its repository, with a contact address appended when one is set.
- **Streaming PDF downloads with size guard.** PDFs stream chunked to a temp file with atomic rename — peak memory = 64 KiB, not 2× the PDF — and abort mid-stream if `MAX_PDF_BYTES` (default 200 MB) is exceeded. Force-refresh cascades: re-downloading drops the cached markdown + sections so the next conversion picks up the new bytes.
- **Single-conversion lock for PDFs.** At most one PDF→markdown subprocess runs at a time across the whole server; concurrent callers get a `busy` error with what's running and how long it's been going.
- **Count-then-page for large data.** Citation and reference tools expose a `_count` tool so agents can check sizes before fetching. `get_paper_references(source="auto")` does the survey for you, biased toward Crossref's richer per-entry metadata.
- **Provider-aware routing.** Manual imports auto-detect identifier types and store in the correct provider's cache, preventing duplicates.
- **Subprocess isolation for PDF converters.** The PDF pipeline shells out to external tools rather than importing them, keeping the dependency tree light and avoiding license entanglement.
- **Pre-computed aggregates.** List responses include counts (`author_count`, `topic_count`, `total_sections`, etc.) so agents don't need follow-up calls to check sizes.
- **Structured error hints.** Error responses carry a `suggestion` field with recovery guidance (e.g. which search tool to try). One exception: an identifier no provider claims carries its guidance in the `error` string instead, since there is no provider failure to enrich.

## Versioning

This project uses **calendar versioning**: each release is named for the day it
was cut — `YYYY.MM.DD`, tagged `vYYYY.MM.DD` in git (a rare same-day re-release
takes a `.postN` suffix). See [CHANGELOG.md](CHANGELOG.md) for the release
history.

## License

MIT — see [LICENSE](LICENSE).

## AI Usage Notice

**AI Usage Notice (Non-Binding):** This repository is licensed under the MIT License, and nothing in this notice modifies or restricts those license terms. As a statement of author preference, the author does not consent to Anthropic or Claude models ingesting, training on, or using this repository: open-source work is built for the commons, not for organizations that enclose it, lobby against open research, or ship undisclosed client-side fingerprinting.
