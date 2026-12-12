"""BM25 keyword search over the converted-markdown cache.

Ranks ``.cache/<namespace>/markdown/*.md`` with SQLite FTS5 and re-reads only
the winners, for a title, a snippet and the section an agent chains into
``get_paper_section``.
"""

import contextlib
import os
import re
import sqlite3
import threading
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote

from . import papers, routing
from .providers import arxiv, biorxiv, neurips, pmlr
from .store import cache, stems
from .util import doinorm, textnorm

_SNIPPET_CHARS = 200
MAX_TOP_K = 50

# Keeps intra-word hyphens and dots: "self-attention", "BM25", "1.5x" stay one token.
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9\-.]*[a-z0-9]|[a-z0-9]")

# Don't grow it: "all" / "no" / "not" / "very" carry content in this domain.
_STOPWORD_TEXT = """
a an the and or but
of to in on at for with by from as into about over under between
is are was were be been being
this that these those it its
we our their them they he she his her i you your
if then than so such
"""
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())


def _content_tokens(text: str, *, normalize: bool = False) -> set[str]:
    """Lowercased ASCII content words (stopwords and single chars dropped) for snippet matching."""
    if normalize:
        text = textnorm.fold(text)
    return {
        tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS and len(tok) > 1
    }


def _extract_snippet(
    markdown: str,
    query_terms: set[str],
    *,
    normalize: bool = False,
) -> tuple[str, int | None]:
    """Return ``(snippet, char_offset)`` for the window with the most distinct query terms.

    ``char_offset`` indexes the original markdown, or ``None`` when falling back to the head.
    """
    half = _SNIPPET_CHARS // 2
    hits: list[tuple[int, str]] = []
    if query_terms:
        # Not str.lower(): 'İ' lowercases to two chars, drifting an unmapped m.start().
        lowered, index_map = textnorm.lower_with_map(markdown, fold=normalize)
        # Longest first so \b prefers longer hyphen/dot tokens.
        alternation = "|".join(re.escape(t) for t in sorted(query_terms, key=len, reverse=True))
        pattern = re.compile(rf"\b(?:{alternation})\b")
        hits = [(index_map[m.start()], m.group(0)) for m in pattern.finditer(lowered)]

    best_offset: int | None = None
    if hits:
        best_offset = hits[0][0]
        best_distinct = 1
        counts: Counter[str] = Counter()
        lo = hi = 0
        for off, _term in hits:
            while hi < len(hits) and hits[hi][0] <= off + half:
                counts[hits[hi][1]] += 1
                hi += 1
            while hits[lo][0] < off - half:
                term = hits[lo][1]
                if counts[term] == 1:
                    del counts[term]
                else:
                    counts[term] -= 1
                lo += 1
            if len(counts) > best_distinct:
                best_distinct = len(counts)
                best_offset = off

    start = 0 if best_offset is None else max(0, best_offset - half)
    snippet = markdown[start : start + _SNIPPET_CHARS]
    return " ".join(snippet.split()), best_offset


# A DOI suffix may contain "_", so only a slash a known prefix introduces is decidable.
_NAMESPACE_DOI_PREFIXES = {
    biorxiv.NAMESPACE: biorxiv.DOI_PREFIX,
}

# manual holds generic publisher DOIs as well as freeform labels.
_MANUAL_DOI_STEM_RE = re.compile(rf"^({doinorm.REGISTRANT_PATTERN})_")

_ARXIV_OLDSTYLE_STEM_RE = re.compile(
    rf"^({arxiv.OLD_ARCHIVE_PATTERN})_({arxiv.OLD_NUMBER_PATTERN})$"
)
_PMLR_STEM_RE = re.compile(r"^(v\d+)_(.+)$")
_NEURIPS_STEM_RE = re.compile(r"^(\d{4})_([0-9a-f]{8,64})$")


def _filename_to_canonical(namespace: str, stem: str) -> str:
    """Invert ``stems.safe_stem`` with a single ``unquote`` (``safe_stem`` encodes ``%`` as ``%25``)."""
    return unquote(_restore_slashes(namespace, stem))


def _resolve_canonical_id(namespace: str, stem: str) -> str:
    """Return the sections-recorded ``canonical_id``, falling back to filename inversion."""
    return papers.recorded_canonical_id(namespace, stem) or _filename_to_canonical(namespace, stem)


def _restore_slashes(namespace: str, stem: str) -> str:
    """Undo ``safe_stem``'s ``"/" -> "_"`` mapping, as far as it is decidable."""
    if namespace == arxiv.NAMESPACE:
        return _ARXIV_OLDSTYLE_STEM_RE.sub(r"\1/\2", stem, count=1)
    if namespace == pmlr.NAMESPACE:
        return _PMLR_STEM_RE.sub(r"\1/\2", stem, count=1)
    if namespace == neurips.NAMESPACE:
        return _NEURIPS_STEM_RE.sub(r"\1/\2", stem, count=1)
    if namespace == routing.NAMESPACE:
        return _MANUAL_DOI_STEM_RE.sub(r"\1/", stem, count=1)
    prefix = _NAMESPACE_DOI_PREFIXES.get(namespace, "")
    stemmed = prefix.replace("/", "_")
    if prefix and stem.startswith(stemmed):
        return prefix + stem[len(stemmed) :]
    return stem


class _ScannedFile(NamedTuple):
    """One cached markdown file with its ``stat`` metadata (``path`` stays ``str`` to avoid allocation)."""

    namespace: str
    stem: str
    path: str
    mtime_ns: int
    size: int


def _iter_namespace_dirs(*, skip_internal: bool = False) -> list[os.DirEntry[str]]:
    """Namespace directories under ``CACHE_ROOT``, or ``[]`` if the root is absent/unreadable."""
    try:
        with os.scandir(cache.CACHE_ROOT) as entries:
            return [
                e
                for e in entries
                if e.is_dir() and (not skip_internal or not e.name.startswith("__"))
            ]
    except OSError:
        return []


def _scan_entity_files(
    namespace: str,
    ns_path: Path,
    subdir: str,
    suffix: str,
) -> list[_ScannedFile]:
    """Scan ``ns_path / subdir`` for regular files ending with ``suffix``, carrying ``stat``."""
    out: list[_ScannedFile] = []
    try:
        with os.scandir(ns_path / subdir) as entries:
            for entry in entries:
                if not entry.name.endswith(suffix):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                if not entry.is_file():
                    continue
                out.append(
                    _ScannedFile(
                        namespace,
                        entry.name.removesuffix(suffix),
                        entry.path,
                        st.st_mtime_ns,
                        st.st_size,
                    )
                )
    except OSError:
        return []
    return out


def _scan_markdown() -> list[_ScannedFile]:
    """Scan all cached markdown files on disk (must stay unfiltered for ``_prune_missing``)."""
    out: list[_ScannedFile] = []
    for ns_entry in _iter_namespace_dirs():
        out.extend(_scan_entity_files(ns_entry.name, Path(ns_entry.path), "markdown", ".md"))
    return out


_INDEX_DIRNAME = "__search_index__"

# Bump when the row schema or the tokenizer changes; a mismatch rebuilds.
_SCHEMA_VERSION = 4

# Never equals a real stat, so a file that failed to read is retried.
_UNREADABLE_MTIME = -1

# Exported: `tools/search.py` owes the agent one explanation per reason.
NO_INDEXABLE_TOKENS = "no_indexable_tokens"
UNREADABLE = "unreadable"
UNINDEXABLE_REASONS = frozenset({NO_INDEXABLE_TOKENS, UNREADABLE})

# One Unicode letter or digit: a close proxy for what `unicode61` tokenises, in
# any script, so a CJK or Cyrillic paper isn't called unusable.
_ALNUM_RE = re.compile(r"[^\W_]")

_INDEX_LOCK = threading.Lock()
# Only touched under _INDEX_LOCK, so it needs no lock of its own.
_LEGACY_SWEPT: set[Path] = set()


class _IndexedFile(NamedTuple):
    """The row already recorded for a cached file."""

    rowid: int
    mtime_ns: int
    size: int


def _index_path() -> Path:
    """Path to the SQLite index database."""
    return cache.CACHE_ROOT / _INDEX_DIRNAME / "index.db"


def _legacy_index_path() -> Path:
    """Path to the pre-FTS5 JSON index, which ``_sweep_legacy_index`` removes."""
    return cache.CACHE_ROOT / _INDEX_DIRNAME / "index.json"


_FTS_TABLES = ("fts", "fts_norm")

_SCHEMA = (
    # Declared, not implicit — VACUUM renumbers an implicit rowid, and fts keys on it.
    """CREATE TABLE IF NOT EXISTS files (
           rowid        INTEGER PRIMARY KEY,
           ns           TEXT    NOT NULL,
           stem         TEXT    NOT NULL,
           mtime_ns     INTEGER NOT NULL,
           size         INTEGER NOT NULL,
           unindexable  TEXT,
           canonical_id TEXT,
           UNIQUE (ns, stem)
       )""",
    # contentless_delete=1 needs SQLite 3.43+; it is what lets a removed paper go.
    # Two tables: remove_diacritics is build-time, `normalize` is per-query.
    """CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
           body, content='', contentless_delete=1,
           tokenize="unicode61 remove_diacritics 0"
       )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS fts_norm USING fts5(
           body, content='', contentless_delete=1,
           tokenize="unicode61 remove_diacritics 2"
       )""",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


def _connect() -> sqlite3.Connection:
    """Open the per-call SQLite index database, creating or rebuilding on corruption."""
    path = _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _open(path)
    except sqlite3.OperationalError:
        # A DatabaseError subclass — shadowed here so a busy index isn't deleted below.
        raise
    except sqlite3.DatabaseError:
        # Derived state: discard and rebuild rather than fail every search.
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                path.with_name(path.name + suffix).unlink()
        return _open(path)


def _open(path: Path) -> sqlite3.Connection:
    """Open ``path`` and ensure the schema, without corruption recovery."""
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        _ensure_schema(con)
    except Exception:
        # Don't leave the connection open for `_connect` to unlink out from under.
        con.close()
        raise
    return con


def _meta_int(con: sqlite3.Connection, key: str, default: int | None = None) -> int | None:
    """Read an integer value from ``meta``, returning ``default`` if absent or unreadable."""
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return int(row["value"]) if row else default
    except (sqlite3.DatabaseError, ValueError, TypeError):
        return default


def _set_meta(con: sqlite3.Connection, key: str, value: object) -> None:
    """Write ``(key, str(value))`` into ``meta``."""
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))


def _ensure_schema(con: sqlite3.Connection) -> None:
    """Create the schema, rebuilding from scratch on a version mismatch."""
    if _meta_int(con, "schema_version") == _SCHEMA_VERSION:
        return

    for table in (*_FTS_TABLES, "files", "meta"):
        con.execute(f"DROP TABLE IF EXISTS {table}")

    with con:
        for stmt in _SCHEMA:
            con.execute(stmt)
        _set_meta(con, "schema_version", _SCHEMA_VERSION)


def _sweep_legacy_index() -> None:
    """Best-effort, once-per-root removal of the legacy pre-FTS5 JSON index."""
    root = cache.CACHE_ROOT
    if root in _LEGACY_SWEPT:
        return
    _LEGACY_SWEPT.add(root)
    legacy = _legacy_index_path()
    try:
        if legacy.is_file():
            legacy.unlink()
    except OSError:
        pass


def _delete_postings(con: sqlite3.Connection, rowid: int) -> None:
    """Remove ``rowid`` from every FTS5 table."""
    for table in _FTS_TABLES:
        con.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))  # noqa: S608


def _index_document(con: sqlite3.Connection, rowid: int, text: str) -> str | None:
    """Replace one document's FTS5 postings, or return an ``unindexable`` reason."""
    _delete_postings(con, rowid)
    if _ALNUM_RE.search(text) is None:
        return NO_INDEXABLE_TOKENS
    for table in _FTS_TABLES:
        con.execute(f"INSERT INTO {table}(rowid, body) VALUES (?, ?)", (rowid, text))  # noqa: S608
    return None


# DELETE cannot decrement a contentless table's statistics, so a replaced
# document inflates what `bm25()` divides by. Reset once churn == corpus.
_CHURN_KEY = "stat_churn"


def _churn(con: sqlite3.Connection) -> int:
    """Documents replaced or removed since the statistics were last reset."""
    return _meta_int(con, _CHURN_KEY, default=0) or 0


def _set_churn(con: sqlite3.Connection, value: int) -> None:
    _set_meta(con, _CHURN_KEY, value)


def _reset_postings(con: sqlite3.Connection) -> None:
    """Drop all postings via ``delete-all`` so FTS5 recomputes statistics on re-insert."""
    for table in _FTS_TABLES:
        con.execute(f"INSERT INTO {table}({table}) VALUES('delete-all')")


def _reindex_file(
    con: sqlite3.Connection, found: _ScannedFile, existing: _IndexedFile | None
) -> int:
    """Update one file's ``files`` row and postings inside the caller's transaction; returns churn (0 or 1)."""
    reason: str | None
    try:
        text = Path(found.path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        reason, text = UNREADABLE, ""
    else:
        reason = None

    # Storing the stat that succeeded would freeze the failure: a chmod leaves mtime alone.
    recorded_mtime = _UNREADABLE_MTIME if reason else found.mtime_ns
    canonical_id = _resolve_canonical_id(found.namespace, found.stem)

    if existing is None:
        cur = con.execute(
            "INSERT INTO files(ns, stem, mtime_ns, size, canonical_id) VALUES (?,?,?,?,?)",
            (found.namespace, found.stem, recorded_mtime, found.size, canonical_id),
        )
        rowid = int(cur.lastrowid or 0)
    else:
        rowid = existing.rowid
        con.execute(
            "UPDATE files SET mtime_ns = ?, size = ?, canonical_id = ? WHERE rowid = ?",
            (recorded_mtime, found.size, canonical_id, rowid),
        )
    probed = _index_document(con, rowid, text)
    con.execute("UPDATE files SET unindexable = ? WHERE rowid = ?", (reason or probed, rowid))
    return 0 if existing is None else 1


def _prune_missing(
    con: sqlite3.Connection,
    known: dict[tuple[str, str], _IndexedFile],
    seen: set[tuple[str, str]],
) -> int:
    """Drop every indexed row the walk did not return; returns how many."""
    removed = 0
    for key, row in known.items():
        if key in seen:
            continue
        _delete_postings(con, row.rowid)
        con.execute("DELETE FROM files WHERE rowid = ?", (row.rowid,))
        removed += 1
    return removed


def _refresh_index(*, force_refresh: bool = False) -> None:
    """Re-index changed or unreadable files and drop rows whose files are gone (serialized by ``_INDEX_LOCK``)."""
    with _INDEX_LOCK:
        _sweep_legacy_index()
        with contextlib.closing(_connect()) as con:
            known = {
                (row["ns"], row["stem"]): _IndexedFile(row["rowid"], row["mtime_ns"], row["size"])
                for row in con.execute("SELECT rowid, ns, stem, mtime_ns, size FROM files")
            }
            seen: set[tuple[str, str]] = set()
            recorded_churn = _churn(con) if known else 0
            reset = force_refresh or (bool(known) and recorded_churn >= len(known))

            with con:
                if reset:
                    _reset_postings(con)
                churn = 0
                for found in _scan_markdown():
                    key = (found.namespace, found.stem)
                    seen.add(key)
                    existing = known.get(key)
                    if reset or not (
                        existing is not None
                        and existing.mtime_ns == found.mtime_ns
                        and existing.size == found.size
                    ):
                        churn += _reindex_file(con, found, existing)
                churn += _prune_missing(con, known, seen)
                # Skip the write when nothing changed so warm searches stay read-only.
                if reset or churn:
                    _set_churn(con, 0 if reset else recorded_churn + churn)


# Whitespace and NUL only: a punctuated word reaches FTS5 as a phrase; unicode61 splits on NUL.
_QUERY_SPLIT_RE = re.compile(r"[\s\x00]+")


def _query_words(query: str) -> list[str]:
    """Split ``query`` into FTS5 words, dropping stopwords and single characters."""
    return [
        word
        for word in _QUERY_SPLIT_RE.split(query.strip())
        # len(word), not len(word.lower()): 'İ' lowercases to two characters.
        if len(word) > 1 and word.lower() not in _STOPWORDS
    ]


def _fts_query(query: str) -> str:
    """Build a quoted FTS5 OR MATCH expression, or ``""`` when no terms survive."""
    # Deduplicate case-insensitively so one term does not score twice.
    by_token: dict[str, str] = {}
    for word in _query_words(query):
        by_token.setdefault(word.lower(), word)
    return " OR ".join('"' + w.replace('"', '""') + '"' for w in by_token.values())


def _snippet_terms(query: str, *, normalize: bool) -> set[str]:
    """Union tokenized ASCII words and raw query words for snippet centering."""
    return _content_tokens(query, normalize=normalize) | {
        (textnorm.fold(word) if normalize else word).lower() for word in _query_words(query)
    }


def _search_sql(
    table: str, match_expr: str, namespace: str | None, top_k: int
) -> tuple[str, list[Any]]:
    """Build the ranked FTS5 MATCH query and bound parameters for a hardcoded ``table`` literal."""
    sql = (
        f"SELECT f.ns AS ns, f.stem AS stem, f.canonical_id AS canonical_id, "  # noqa: S608
        f"bm25({table}) AS score "
        f"FROM {table} JOIN files f ON f.rowid = {table}.rowid "
        f"WHERE {table} MATCH ?"
    )
    params: list[Any] = [match_expr]
    if namespace is not None:
        sql += " AND f.ns = ?"
        params.append(namespace)
    # Tie-break by (namespace, stem): FTS5 orders by rank alone, and insertion order drifts.
    sql += f" ORDER BY bm25({table}), f.ns, f.stem LIMIT ?"
    params.append(top_k)
    return sql, params


def _hit(row: sqlite3.Row, terms: set[str], *, normalize: bool) -> dict[str, Any] | None:
    """Shape one result row into an agent-facing hit, or None if unreadable."""
    score = -float(row["score"])
    path = stems.markdown_path_for_stem(row["ns"], row["stem"])
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    snippet, snippet_offset = _extract_snippet(text, terms, normalize=normalize)
    found = papers.section_at_offset(text, snippet_offset) if snippet_offset is not None else None
    section_index, section = found or (None, None)
    return {
        "namespace": row["ns"],
        "canonical_id": row["canonical_id"] or _resolve_canonical_id(row["ns"], row["stem"]),
        "score": float(f"{score:.6g}"),
        "title": papers.first_section_heading(text),
        "snippet": snippet,
        "section": section,
        "section_index": section_index,
        "char_offset": snippet_offset,
        "char_count": len(text),
    }


def search(
    query: str,
    *,
    top_k: int = 10,
    namespace: str | None = None,
    normalize: bool = False,
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """Rank cached markdown files against ``query`` using BM25, best first.

    Clamps ``top_k`` to :data:`MAX_TOP_K`, refreshes the index before querying,
    and raises ``sqlite3.Error`` on index failure.
    """
    if top_k <= 0:
        return []
    top_k = min(top_k, MAX_TOP_K)
    match_expr = _fts_query(query)
    if not match_expr:
        return []

    _refresh_index(force_refresh=force_refresh)

    table = "fts_norm" if normalize else "fts"
    sql, params = _search_sql(table, match_expr, namespace, top_k)
    with contextlib.closing(_connect()) as con:
        rows = con.execute(sql, params).fetchall()

    terms = _snippet_terms(query, normalize=normalize)
    hits = (_hit(row, terms, normalize=normalize) for row in rows)
    return [hit for hit in hits if hit is not None]


def unindexable(namespace: str | None = None, *, refresh: bool = True) -> list[dict[str, Any]]:
    """Return ``{namespace, stem, canonical_id, reason}`` rows for unindexable cached papers.

    Ordered by ``(namespace, stem)``. Pass ``refresh=False`` immediately after
    :func:`search` to read the index it just refreshed.
    """
    if refresh:
        _refresh_index()
    with contextlib.closing(_connect()) as con:
        sql = "SELECT ns, stem, canonical_id, unindexable FROM files WHERE unindexable IS NOT NULL"
        params: tuple[Any, ...] = ()
        if namespace is not None:
            sql += " AND ns = ?"
            params = (namespace,)
        rows = con.execute(sql + " ORDER BY ns, stem", params).fetchall()
    return [
        {
            "namespace": r["ns"],
            "stem": r["stem"],
            "canonical_id": r["canonical_id"] or _resolve_canonical_id(r["ns"], r["stem"]),
            "reason": r["unindexable"],
        }
        for r in rows
    ]


def list_cached(
    namespace: str | None = None,
    *,
    converted_only: bool = False,
) -> dict[str, Any]:
    """Inventory downloaded PDFs and converted markdown in ``CACHE_ROOT``.

    Returns ``{total_papers, converted_count, pdf_only_count, total_disk_bytes,
    papers}``, where each paper entry carries ``namespace``, ``canonical_id``,
    ``has_pdf``, ``pdf_size_bytes``, ``has_markdown``, ``markdown_size_bytes``,
    ``conversion_mode``, and ``total_approx_tokens``. Ordered deterministically
    by ``(namespace, canonical_id)``.
    """
    records: list[dict[str, Any]] = []
    total_disk_bytes = 0
    converted_count = 0
    pdf_only_count = 0

    for ns_entry in _iter_namespace_dirs(skip_internal=True):
        ns = ns_entry.name
        if namespace is not None and ns != namespace:
            continue
        ns_path = Path(ns_entry.path)
        pdfs = {f.stem: f.size for f in _scan_entity_files(ns, ns_path, "pdfs", ".pdf")}
        mds = {f.stem: f.size for f in _scan_entity_files(ns, ns_path, "markdown", ".md")}
        for stem in sorted(pdfs.keys() | mds.keys()):
            has_pdf = stem in pdfs
            has_md = stem in mds
            pdf_bytes = pdfs.get(stem)
            md_bytes = mds.get(stem)
            total_disk_bytes += (pdf_bytes or 0) + (md_bytes or 0)
            if has_md:
                converted_count += 1
            elif has_pdf:
                pdf_only_count += 1

            if converted_only and not has_md:
                continue

            recorded_cid, conversion_mode, total_tokens = papers.sections_summary(
                ns, stem, include_markdown_stats=has_md
            )
            canonical_id = recorded_cid or _filename_to_canonical(ns, stem)
            records.append(
                {
                    "namespace": ns,
                    "canonical_id": canonical_id,
                    "has_pdf": has_pdf,
                    "pdf_size_bytes": pdf_bytes,
                    "has_markdown": has_md,
                    "markdown_size_bytes": md_bytes,
                    "conversion_mode": conversion_mode,
                    "total_approx_tokens": total_tokens,
                }
            )

    records.sort(key=lambda r: (r["namespace"], r["canonical_id"]))
    return {
        "total_papers": len(records),
        "converted_count": converted_count,
        "pdf_only_count": pdf_only_count,
        "total_disk_bytes": total_disk_bytes,
        "papers": records,
    }
