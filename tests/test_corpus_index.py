"""Tests for the SQLite FTS5 corpus index: incremental refresh, I/O resilience, and concurrency."""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from academic_tools_mcp import corpus, server
from academic_tools_mcp.store import cache
from tests.helpers.conversion_fakes import seed_markdown


@pytest.fixture
def corpus_cache():
    """The per-test cache root, already redirected by ``conftest``."""
    return cache.CACHE_ROOT


def _raise_oserror(*args, **kwargs):
    """Stand-in for a stat/unlink that fails."""
    raise OSError("nope")


class _FakeScandir(list):
    """A scandir stand-in: iterable, and usable as the context manager it is."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# Persistent incremental index
# ---------------------------------------------------------------------------


class TestIncrementalIndex:
    """The SQLite FTS5 index: incremental refresh, pruning, self-healing.

    These assert observable behaviour — what gets re-read, what the index
    contains, what survives corruption — rather than the previous JSON
    index's internals, so a future format change doesn't break them again.
    """

    def _count_markdown_reads(self, monkeypatch):
        """Record every markdown file read, so re-reads are countable.

        The old suite counted ``_content_tokens`` calls; FTS5 tokenises inside
        SQLite, so the observable cost is the file read.
        """
        seen: list[str] = []
        real = Path.read_text

        def counting(self, *a, **kw):
            if self.suffix == ".md":
                seen.append(self.stem)
            return real(self, *a, **kw)

        monkeypatch.setattr(Path, "read_text", counting)
        return seen

    def _index_rows(self):
        con = corpus._connect()
        try:
            return {(r["ns"], r["stem"]) for r in con.execute("SELECT ns, stem FROM files")}
        finally:
            con.close()

    def test_index_is_created_and_populated(self, corpus_cache):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")

        hits = corpus.search("attention")

        assert len(hits) == 1
        assert corpus._index_path().exists()
        assert self._index_rows() == {("arxiv", "2301.00001")}

    def test_unchanged_files_are_not_reread(self, corpus_cache, monkeypatch):
        body = "# Paper\n\n## Abstract\n\n" + "attention transformer " * 50
        seed_markdown("arxiv", "2301.00001", body)
        corpus.search("attention")  # build

        seen = self._count_markdown_reads(monkeypatch)
        corpus.search("attention")

        # Only the winner is re-read, to extract its snippet — never for
        # re-indexing.
        assert seen.count("2301.00001") == 1

    def test_content_change_is_picked_up(self, corpus_cache):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention\n")
        assert corpus.search("diffusion") == []

        seed_markdown("arxiv", "2301.00001", "# P\n\ndiffusion model\n")

        assert len(corpus.search("diffusion")) == 1

    def test_unchanged_sibling_not_reindexed(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "stable", "# A\n\nattention alpha\n")
        seed_markdown("arxiv", "churn", "# B\n\nattention beta\n")
        corpus.search("attention")

        seed_markdown("arxiv", "churn", "# B\n\nattention gamma\n")
        seen = self._count_markdown_reads(monkeypatch)
        corpus.search("zzzznomatch")

        assert "churn" in seen
        assert "stable" not in seen

    def test_deletion_pruning(self, corpus_cache):
        seed_markdown("arxiv", "keep", "# A\n\nattention alpha\n")
        seed_markdown("arxiv", "gone", "# B\n\nattention beta\n")
        corpus.search("attention")
        assert self._index_rows() == {("arxiv", "keep"), ("arxiv", "gone")}

        (corpus_cache / "arxiv" / "markdown" / "gone.md").unlink()
        hits = corpus.search("attention")

        assert [h["canonical_id"] for h in hits] == ["keep"]
        assert self._index_rows() == {("arxiv", "keep")}

    def test_namespace_filter_restricts_results(self, corpus_cache):
        seed_markdown("arxiv", "a", "# A\n\nshared model term\n")
        seed_markdown("manual", "b", "# B\n\nshared model term\n")

        hits = corpus.search("model", namespace="manual")

        assert [h["namespace"] for h in hits] == ["manual"]

    def test_corrupt_index_self_heals(self, corpus_cache):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")
        corpus.search("attention")

        corpus._index_path().write_bytes(b"this is not a database at all")

        # Derived state: discard and rebuild rather than failing every search.
        hits = corpus.search("attention")
        assert len(hits) == 1

    def test_schema_version_mismatch_rebuilds(self, corpus_cache):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")
        corpus.search("attention")

        con = corpus._connect()
        with con:
            con.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
        con.close()

        hits = corpus.search("attention")
        assert len(hits) == 1
        con = corpus._connect()
        version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        con.close()
        assert int(version) == corpus._SCHEMA_VERSION

    def test_force_refresh_reindexes_despite_stale_signal(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")
        corpus.search("attention")

        seen = self._count_markdown_reads(monkeypatch)
        corpus.search("zzzznomatch", force_refresh=True)

        assert "2301.00001" in seen

    def test_normalize_and_default_share_one_index(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "2301.00002", "# S\n\nGutiérrez method\n")
        corpus.search("gutierrez", normalize=True)

        seen = self._count_markdown_reads(monkeypatch)
        corpus.search("gutierrez", normalize=True)
        corpus.search("method")

        # Flipping the mode must not rebuild: both tables are populated in
        # the same pass, so only snippet re-reads happen.
        assert seen.count("2301.00002") <= 2

    def test_concurrent_searches_no_corruption(self, corpus_cache):
        for i in range(8):
            seed_markdown(
                "arxiv",
                f"230{i}.00001",
                f"# Paper {i}\n\n## Abstract\n\nattention transformer model.\n",
            )

        def run():
            return corpus.search("attention transformer")

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [f.result() for f in [pool.submit(run) for _ in range(8)]]

        assert all(len(r) == len(results[0]) for r in results)
        assert len(self._index_rows()) == 8

    def test_index_dir_not_walked(self, corpus_cache):
        # Asserted against the walker the refresh actually runs: the reserved
        # dir holds the database, not markdown, so indexing it would index the
        # index.
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention\n")
        corpus.search("attention")
        assert corpus._index_path().exists()
        walked = corpus._scan_markdown()
        assert all(f.namespace != corpus._INDEX_DIRNAME for f in walked)
        assert all(ns != corpus._INDEX_DIRNAME for ns, _ in self._index_rows())

    def test_legacy_json_index_is_swept_away(self, corpus_cache):
        legacy = corpus._legacy_index_path()
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text('{"version": 1, "entries": {}}')
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention\n")

        corpus.search("attention")

        assert not legacy.exists(), "the replaced 193 MB JSON index should be removed"


class TestIndexFailuresAreNotSilent:
    """A gap in the index must reach the agent, never look like "no results".

    ``unindexable`` exists because a paper absent from the index is invisible
    to BM25 but silently so. The same argument applies to an index that cannot
    be read at all.
    """

    def test_a_transient_read_failure_is_retried_not_frozen(self, corpus_cache, monkeypatch):
        """A file untouched since a failed read must still be picked up later.

        Recording the stat that succeeded alongside the failure would freeze
        it: the ``(mtime, size)`` signal would match forever, so a lock that
        cleared or a chmod (which leaves mtime alone) would never be noticed.
        """
        path = seed_markdown("arxiv", "locked", "# L\n\nattention here.\n")
        original_read = Path.read_text
        broken = True

        def selective_read(self, *args, **kwargs):
            if broken and self.name == "locked.md":
                raise OSError("locked")
            return original_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", selective_read)
        assert corpus.search("attention") == []
        assert [r["reason"] for r in corpus.unindexable()] == ["unreadable"]

        broken = False  # the lock cleared; the file itself never changed
        assert path.stat().st_mtime_ns == path.stat().st_mtime_ns

        hits = corpus.search("attention")
        assert [h["canonical_id"] for h in hits] == ["locked"]
        assert corpus.unindexable() == []

    def test_a_real_io_failure_reports_the_unreadable_reason(self, corpus_cache, monkeypatch):
        # The engine's own `unreadable` path, not a monkeypatched `unindexable`.
        seed_markdown("arxiv", "ghost", "# G\n\nattention.\n")
        original_read = Path.read_text

        def selective_read(self, *args, **kwargs):
            if self.name == "ghost.md":
                raise OSError("vanished")
            return original_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", selective_read)
        corpus.search("attention")

        assert corpus.unindexable() == [
            {
                "namespace": "arxiv",
                "stem": "ghost",
                "canonical_id": "ghost",
                "reason": "unreadable",
            }
        ]

    def test_a_paper_that_becomes_unreadable_loses_its_postings(self, corpus_cache, monkeypatch):
        """Otherwise it keeps matching a file that can no longer be read.

        `search` drops such a winner when the re-read fails, so the hit does
        not surface — but it consumed a `top_k` slot on the way, and the paper
        is reported unreadable while still holding postings that say otherwise.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention model.\n")
        assert len(corpus.search("attention")) == 1

        original_read = Path.read_text

        def selective_read(self, *args, **kwargs):
            if self.name == "p.md":
                raise OSError("vanished")
            return original_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", selective_read)
        # Touch it so the (mtime, size) signal marks it changed.
        (corpus_cache / "arxiv" / "markdown" / "p.md").write_text("# P\n\nattention model!\n")

        assert corpus.search("attention") == []
        assert [r["reason"] for r in corpus.unindexable()] == ["unreadable"]

        con = corpus._connect()
        try:
            for table in ("fts", "fts_norm"):
                assert con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, (
                    "stale postings must go when a paper stops being readable"
                )
        finally:
            con.close()

    def test_unindexable_without_refresh_does_not_walk_the_corpus(self, corpus_cache, monkeypatch):
        """``refresh=False`` is a contract, not an optimisation.

        ``search_cached_papers`` calls ``search`` (which refreshes) and then
        reads the flags in the same hop; refreshing again would double the
        corpus walk on every tool call.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        corpus.search("attention")

        called = False

        def _boom(**kwargs):
            nonlocal called
            called = True

        monkeypatch.setattr(corpus, "_refresh_index", _boom)
        assert corpus.unindexable(refresh=False) == []
        assert not called

    @staticmethod
    def _break_the_index():
        """Leave the schema version current but drop the table it describes.

        A realistic inconsistency, and the one shape `_connect` cannot heal:
        the file is a valid database, so there is nothing to discard, and the
        meta row asserts the tables exist.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        assert len(corpus.search("attention")) == 1
        con = corpus._connect()
        with con:
            con.execute("DROP TABLE fts")
        con.close()

    def test_an_unreadable_index_raises_rather_than_reporting_no_hits(self, corpus_cache):
        """A broken index must not look like an empty corpus.

        Every query word is a quoted phrase, so FTS5 has no syntax error left
        to raise here — what a blanket catch swallows is an operational
        failure, answered to the agent as a confident "no paper mentions this".
        """
        self._break_the_index()

        with pytest.raises(sqlite3.OperationalError):
            corpus.search("attention")

    @pytest.mark.asyncio
    async def test_the_tool_reports_an_unreadable_index_as_an_error(self, corpus_cache):
        self._break_the_index()

        result = await server.search_cached_papers("attention")

        assert "error" in result
        assert result["retryable"] is True
        assert "force_refresh" in result["suggestion"]
        assert "result_count" not in result

    def test_a_locked_index_is_raised_not_deleted(self, corpus_cache, monkeypatch):
        """A healthy database that is merely busy must survive the encounter.

        `sqlite3.OperationalError` is a subclass of `sqlite3.DatabaseError`, so
        the corruption handler used to catch "database is locked" and answer it
        by unlinking the index — destroying a good file over a condition that
        clears on its own, and swallowing the very signal `search` raises so an
        agent never reads a busy index as "no paper mentions this".

        Driven at the seam: a real lock takes sqlite3's 5s busy timeout to
        surface, which is half again the whole suite's runtime.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        corpus.search("attention")
        db = corpus._index_path()
        before = db.read_bytes()

        def busy(path):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(corpus, "_open", busy)
        with pytest.raises(sqlite3.OperationalError):
            corpus._connect()

        assert db.read_bytes() == before, "a locked index must not be discarded"

    def test_a_corrupt_index_is_still_discarded(self, corpus_cache):
        # The other half of the same branch: not a database at all, so there is
        # nothing to preserve and rebuilding is the only way to answer at all.
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        corpus.search("attention")
        corpus._index_path().write_bytes(b"not a database")

        assert len(corpus.search("attention")) == 1

    @pytest.mark.asyncio
    async def test_an_uncreatable_index_directory_is_reported(self, corpus_cache, monkeypatch):
        """`_connect` mkdirs, and mkdir raises OSError — not an sqlite3.Error.

        A read-only cache root would otherwise escape the tool's envelope as an
        unhandled exception rather than the documented {error} shape.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")

        def unwritable(*args, **kwargs):
            raise PermissionError("read-only file system")

        monkeypatch.setattr(Path, "mkdir", unwritable)
        result = await server.search_cached_papers("attention")

        assert "error" in result
        assert result["retryable"] is True
        assert "result_count" not in result

    def test_a_failed_open_closes_its_connection(self, corpus_cache, monkeypatch):
        """`_open` must leave nothing behind, whatever the failure was.

        The handler exists to avoid leaking a connection, which has nothing to
        do with which exception occurred — and `sqlite3.InterfaceError` is a
        sibling of `DatabaseError`, not a subclass, so naming one branch of the
        hierarchy missed cases and left `_connect` unlinking a file it still
        held open.
        """
        corpus._index_path().parent.mkdir(parents=True, exist_ok=True)
        closed: list[bool] = []
        real_connect = sqlite3.connect

        class _SpyConnection:
            def __init__(self, con):
                self._con = con

            def __getattr__(self, name):
                return getattr(self._con, name)

            def __setattr__(self, name, value):
                if name == "_con":
                    super().__setattr__(name, value)
                else:
                    setattr(self._con, name, value)

            def close(self):
                closed.append(True)
                self._con.close()

        monkeypatch.setattr(corpus.sqlite3, "connect", lambda p: _SpyConnection(real_connect(p)))

        def boom(con):
            raise sqlite3.InterfaceError("not a DatabaseError")

        monkeypatch.setattr(corpus, "_ensure_schema", boom)
        with pytest.raises(sqlite3.InterfaceError):
            corpus._open(corpus._index_path())

        assert closed == [True], "the connection must be closed before the error propagates"

    def test_a_non_integer_schema_version_rebuilds(self, corpus_cache):
        """An unreadable version must rebuild, not be stamped current.

        "Search still works" proves nothing here — the tables were already
        correct. A version we cannot parse says nothing about the shape of the
        tables beneath it, so the postings have to be discarded and rebuilt;
        the old code skipped the drops and re-stamped whatever was on disk.
        """
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        corpus.search("attention")

        con = corpus._connect()
        with con:
            con.execute("UPDATE meta SET value = 'not a version' WHERE key = 'schema_version'")
        con.close()

        con = corpus._connect()
        try:
            assert con.execute("SELECT count(*) FROM fts").fetchone()[0] == 0, (
                "the postings should have been dropped, not certified"
            )
            version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        finally:
            con.close()
        assert int(version[0]) == corpus._SCHEMA_VERSION

        # And the corpus is re-indexed on the next search, as after any rebuild.
        assert len(corpus.search("attention")) == 1

    @pytest.mark.asyncio
    async def test_a_query_that_searched_nothing_reports_no_gaps(self, corpus_cache):
        """An all-stopword query short-circuits before the refresh, so it has
        no diagnostic to offer — and must not invent one from a cold index."""
        seed_markdown("manual", "punctuation", "# ---\n\n... !!!\n")

        result = await server.search_cached_papers("the and of")

        assert result["result_count"] == 0
        assert "unindexable_count" not in result
        # No corpus was walked, so the punctuation-only paper is not yet known
        # to be unindexable — reporting it would be inventing a diagnostic.
        con = corpus._connect()
        try:
            assert con.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
        finally:
            con.close()


class TestTheCorpusWalkSurvivesIO:
    """The walk degrades around what it cannot read; it never fails a search."""

    def test_a_cache_root_that_does_not_exist_is_an_empty_corpus(self, monkeypatch):
        monkeypatch.setattr(cache, "CACHE_ROOT", cache.CACHE_ROOT / "never-created")
        assert corpus._scan_markdown() == []
        assert corpus.search("attention") == []

    def test_a_stray_file_at_the_cache_root_is_not_a_namespace(self, corpus_cache):
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        (corpus_cache / "README").write_text("not a namespace")

        assert [f.namespace for f in corpus._scan_markdown()] == ["arxiv"]

    def test_an_unreadable_cache_root_is_an_empty_corpus(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        real_scandir = os.scandir

        def guarded(path):
            if Path(path) == cache.CACHE_ROOT:
                raise PermissionError("no")
            return real_scandir(path)

        monkeypatch.setattr(corpus.os, "scandir", guarded)
        assert corpus._scan_markdown() == []

    def test_an_unreadable_namespace_is_skipped_not_fatal(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        seed_markdown("manual", "q", "# Q\n\nattention.\n")
        real_scandir = os.scandir

        def guarded(path):
            if Path(path).parent.name == "manual":
                raise PermissionError("no")
            return real_scandir(path)

        monkeypatch.setattr(corpus.os, "scandir", guarded)
        assert [f.namespace for f in corpus._scan_markdown()] == ["arxiv"]

    def test_a_file_that_cannot_be_statted_is_skipped(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        seed_markdown("arxiv", "ghost", "# G\n\nattention.\n")
        real_scandir = os.scandir

        class _UnstattableEntry:
            """A DirEntry whose stat() fails — the real one is read-only."""

            def __init__(self, entry):
                self._entry = entry
                self.name = entry.name
                self.path = entry.path

            def is_dir(self):
                return self._entry.is_dir()

            def stat(self):
                raise OSError("nope")

        def guarded(path):
            with real_scandir(path) as it:
                return _FakeScandir(_UnstattableEntry(e) if e.name == "ghost.md" else e for e in it)

        monkeypatch.setattr(corpus.os, "scandir", guarded)
        assert [f.stem for f in corpus._scan_markdown()] == ["p"]

    def test_a_non_markdown_file_is_ignored(self, corpus_cache):
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")
        (corpus_cache / "arxiv" / "markdown" / "notes.txt").write_text("attention")

        assert [f.stem for f in corpus._scan_markdown()] == ["p"]

    def test_a_legacy_index_that_cannot_be_deleted_is_left_alone(self, corpus_cache, monkeypatch):
        legacy = corpus._legacy_index_path()
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("{}")
        monkeypatch.setattr(Path, "unlink", _raise_oserror)
        seed_markdown("arxiv", "p", "# P\n\nattention.\n")

        # Best-effort: the search still succeeds.
        assert len(corpus.search("attention")) == 1


class TestConcurrentRefreshUnderChurn:
    def test_searches_interleaved_with_writes_leave_a_consistent_index(self, corpus_cache):
        """The interleaving ``_INDEX_LOCK`` exists for: concurrent *writers*.

        Eight identical searches over a static corpus never contend; this adds
        and removes files underneath them while they run.
        """
        for i in range(6):
            seed_markdown("arxiv", f"base{i}", f"# B{i}\n\nattention model.\n")

        def churn(i):
            path = seed_markdown("manual", f"churn{i}", f"# C{i}\n\nattention model.\n")
            hits = corpus.search("attention", top_k=50)
            path.unlink()
            return hits

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [f.result() for f in [pool.submit(churn, i) for i in range(8)]]

        assert all(isinstance(r, list) for r in results)
        # Whatever the interleaving, the settled index names exactly the files
        # still on disk.
        corpus.search("attention")
        con = corpus._connect()
        try:
            rows = {(r["ns"], r["stem"]) for r in con.execute("SELECT ns, stem FROM files")}
        finally:
            con.close()
        assert rows == {("arxiv", f"base{i}") for i in range(6)}


# ---------------------------------------------------------------------------
# In-memory index memo (avoid re-parsing index.json when nothing changed)
# ---------------------------------------------------------------------------


class TestIndexReuse:
    """The index is not rebuilt when nothing changed.

    The JSON index guarded this with an in-memory memo keyed on the file's
    stat signature — a whole mechanism that existed because parsing 193 MB
    on every query was untenable. SQLite has no equivalent cost, so the
    property is now simply that unchanged documents are not re-read.
    """

    def test_unchanged_corpus_triggers_no_reindex(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")
        corpus.search("attention")

        indexed: list[int] = []
        churn_writes: list[int] = []
        real = corpus._index_document
        real_set_churn = corpus._set_churn
        monkeypatch.setattr(
            corpus,
            "_index_document",
            lambda con, rowid, text: (indexed.append(rowid), real(con, rowid, text))[1],
        )
        monkeypatch.setattr(
            corpus,
            "_set_churn",
            lambda con, val: (churn_writes.append(val), real_set_churn(con, val))[1],
        )
        corpus.search("attention")

        assert indexed == [], "an unchanged corpus must not be re-indexed"
        assert churn_writes == [], "an unchanged corpus must not write stat_churn"

    def test_corpus_edit_triggers_reindex(self, corpus_cache, monkeypatch):
        seed_markdown("arxiv", "2301.00001", "# P\n\nattention model\n")
        corpus.search("attention")

        indexed: list[int] = []
        real = corpus._index_document
        monkeypatch.setattr(
            corpus,
            "_index_document",
            lambda con, rowid, text: (indexed.append(rowid), real(con, rowid, text))[1],
        )
        seed_markdown("arxiv", "2301.00002", "# Q\n\nattention again\n")
        corpus.search("attention")

        assert len(indexed) == 1, "only the new document should be indexed"
