"""The on-disk cache: where it lands, what it stores, and how it expires.

``TestCacheRootResolution`` is the one class here that runs against the
*real* root. Every other test in the suite gets ``cache.CACHE_ROOT``
redirected to ``tmp_path`` by an autouse fixture, so nothing else exercises
the resolution itself -- which is how a move of this module one directory
deeper silently relocated the cache and orphaned everything already in it.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest

from academic_tools_mcp.net import stats
from academic_tools_mcp.store import atomic, cache, singleflight
from tests.helpers.conversion_fakes import (
    c_ctype_locale as _c_ctype_locale,
)


def _backdate(path: Path, seconds: float, *, now: float | None = None) -> None:
    base = path.stat().st_mtime if now is None else now
    t = base - seconds
    os.utime(path, (t, t))


class TestNamespaceVocabulary:
    """The cache namespace strings are frozen, and deliberately hardcoded here.

    A namespace is an on-disk directory name, so it is a data-compatibility
    surface, not an implementation detail: changing one orphans every artifact
    already filed under it, silently and without an error. It is independent of
    the module that declares it -- ``providers/acl.py`` still declares
    ``acl_anthology``, and ``openaccess.py`` still declares
    ``oa_download``.

    Spelled out rather than derived, because the whole point is to disagree
    with the source when the source changes. A rename that also rewrites the
    tests -- which is exactly how ``oa_download`` briefly became
    ``openaccess`` -- passes every test that reads the constant back.
    """

    EXPECTED = frozenset(
        {
            "acl_anthology",
            "arxiv",
            "biorxiv",
            "crossref",
            "manual",
            "neurips",
            "oa_download",
            "openalex",
            "opencitations",
            "openreview",
            "paperswithcode",
            "pmc",
            "pmlr",
            "wikipedia",
        }
    )

    @staticmethod
    def _declared():
        import importlib
        import pkgutil

        import academic_tools_mcp

        found = {}
        for info in pkgutil.walk_packages(
            academic_tools_mcp.__path__, f"{academic_tools_mcp.__name__}."
        ):
            module = importlib.import_module(info.name)
            namespace = getattr(module, "NAMESPACE", None)
            if isinstance(namespace, str):
                found[info.name] = namespace
        return found

    def test_the_scan_found_them(self):
        # Guards the scan: an empty result would make the set check vacuous.
        assert len(self._declared()) == len(self.EXPECTED)

    def test_no_namespace_was_added_renamed_or_dropped(self):
        assert set(self._declared().values()) == self.EXPECTED

    def test_a_module_rename_does_not_move_its_namespace(self):
        declared = self._declared()
        assert declared["academic_tools_mcp.providers.acl"] == "acl_anthology"
        assert declared["academic_tools_mcp.openaccess"] == "oa_download"


class TestCacheRootResolution:
    """Where ``.cache/`` lands, pinned against the *package* rather than
    against this module's own depth.

    The conftest fixture redirects ``cache.CACHE_ROOT`` to ``tmp_path`` for
    every other test in the suite, so nothing else exercises the real
    resolution — which is how a move of ``cache.py`` one directory deeper
    silently relocated the root to ``src/.cache`` and orphaned every artifact
    already cached. The expectation below is derived from where the package
    is installed, so it stays correct if ``cache.py`` moves again.
    """

    @staticmethod
    def _expected_root():
        import academic_tools_mcp

        package_dir = Path(academic_tools_mcp.__file__).resolve().parent
        return package_dir.parent.parent / ".cache"

    def test_default_root_is_beside_the_project_not_inside_src(self, monkeypatch):
        monkeypatch.delenv("CACHE_DIR", raising=False)
        assert cache._resolve_cache_root() == self._expected_root()

    def test_resolution_does_not_depend_on_the_working_directory(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CACHE_DIR", raising=False)
        monkeypatch.chdir(tmp_path)
        assert cache._resolve_cache_root() == self._expected_root()

    def test_cache_dir_env_var_still_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CACHE_DIR", str(tmp_path / "elsewhere"))
        assert cache._resolve_cache_root() == tmp_path / "elsewhere"


class TestBasicCacheOperations:
    def test_cache_dir_is_public_and_namespaced(self, tmp_path, monkeypatch):
        # Public name (no leading underscore) so the PDF-handling modules can
        # build canonical paths without reaching for a private helper.
        assert cache.cache_dir("openalex", "works") == tmp_path / "openalex" / "works"

    def test_put_and_get(self, tmp_path, monkeypatch):
        data = {"id": "W123", "title": "Test Paper"}
        cache.put("openalex", "works", "10.1234/test", data)

        result = cache.get("openalex", "works", "10.1234/test")
        assert result == data

    def test_get_miss(self, tmp_path, monkeypatch):
        assert cache.get("openalex", "works", "nonexistent") is None

    def test_namespacing(self, tmp_path, monkeypatch):
        cache.put("openalex", "works", "key1", {"source": "openalex"})
        cache.put("arxiv", "papers", "key1", {"source": "arxiv"})

        assert cache.get("openalex", "works", "key1")["source"] == "openalex"
        assert cache.get("arxiv", "papers", "key1")["source"] == "arxiv"

    def test_unicode_data(self, tmp_path, monkeypatch):
        data = {"author": "Müller, François-René"}
        cache.put("openalex", "works", "unicode-test", data)

        result = cache.get("openalex", "works", "unicode-test")
        assert result["author"] == "Müller, François-René"

    def test_cache_file_is_valid_json(self, tmp_path, monkeypatch):
        data = {"title": "Test", "year": 2022}
        cache.put("openalex", "works", "json-test", data)

        # Find the file and verify it's readable JSON. After atomic-write,
        # only the canonical .json should remain — no leftover .tmp files.
        files = list((tmp_path / "openalex" / "works").iterdir())
        json_files = [f for f in files if f.suffix == ".json"]
        tmp_files = [f for f in files if f.suffix == ".tmp"]
        assert len(json_files) == 1
        assert tmp_files == []
        parsed = json.loads(json_files[0].read_text())
        assert parsed == data


# ---------------------------------------------------------------------------
# Atomic writes & corruption recovery
# ---------------------------------------------------------------------------


class TestAtomicWritesAndCorruption:
    @pytest.mark.parametrize(
        ("key", "raw"),
        [
            ("corrupt-1", '{"title": "Te'),  # truncated mid-string
            ("listy", json.dumps([1, 2, 3])),  # valid JSON, non-dict
        ],
        ids=["truncated-json", "non-dict-json"],
    )
    def test_malformed_positive_cache_file_self_heals_on_get(self, tmp_path, key, raw):
        """Truncated or non-dict JSON files must not poison the cache: get() returns
        None, unlinks the bad file, and allows a clean subsequent put()."""
        directory = tmp_path / "openalex" / "works"
        directory.mkdir(parents=True)
        bad_path = directory / f"{cache._cache_key(key)}.json"
        bad_path.write_text(raw, encoding="utf-8")

        assert cache.get("openalex", "works", key) is None
        assert not bad_path.exists(), "malformed file should be unlinked on read"

        cache.put("openalex", "works", key, {"title": "Test"})
        assert cache.get("openalex", "works", key) == {"title": "Test"}

    def test_failed_write_does_not_clobber_existing_value(self, tmp_path, monkeypatch):
        """If put() fails partway through (e.g. the JSON encoder raises on
        non-serialisable input), the previously cached value at the canonical
        path must remain intact — the temp file gets cleaned up, the rename
        never happens, and the existing entry is unaffected."""
        cache.put("openalex", "works", "k", {"title": "good"})
        assert cache.get("openalex", "works", "k") == {"title": "good"}

        class Unserializable:
            pass

        try:
            cache.put("openalex", "works", "k", {"obj": Unserializable()})
        except TypeError:
            pass
        else:
            raise AssertionError("expected TypeError on unserialisable payload")

        # Original survives, no leftover .tmp files.
        assert cache.get("openalex", "works", "k") == {"title": "good"}
        leftover_tmps = list((tmp_path / "openalex" / "works").glob("*.tmp"))
        assert leftover_tmps == [], leftover_tmps

    def test_concurrent_writers_dont_corrupt_file(self, tmp_path, monkeypatch):
        """Stress test: many writers hammering the same key produce a final
        file that is always valid JSON and matches one of the inputs. With
        write_text() this could leave a half-written file; with os.replace
        the worst case is "last writer wins", which is fine."""
        import threading

        errors: list[BaseException] = []

        def writer(i: int):
            try:
                for _ in range(20):
                    cache.put("ns", "ent", "shared", {"writer": i, "payload": "x" * 500})
            except BaseException as e:  # noqa: BLE001 # pragma: no cover - surfaced via assert
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], errors

        # File is parseable and matches one of the legitimate writes.
        final = cache.get("ns", "ent", "shared")
        assert final is not None
        assert 0 <= final["writer"] < 8
        assert final["payload"] == "x" * 500

        # No stray temp files survived.
        leftover_tmps = list((tmp_path / "ns" / "ent").glob("*.tmp"))
        assert leftover_tmps == [], leftover_tmps

    def test_get_decodes_utf8_under_c_locale(self, tmp_path, monkeypatch):
        """Cache files are always written UTF-8 (ensure_ascii=False), so reads
        must decode UTF-8 too — not the locale default. Under LC_ALL=C the
        preferred encoding is ASCII; a locale-default read of an accented author
        name raises UnicodeDecodeError, and the self-heal path would silently
        delete a perfectly good entry."""
        data = {"author": "Müller, François-René"}
        cache.put("openalex", "works", "loc-test", data)  # write is explicit UTF-8
        path = tmp_path / "openalex" / "works" / f"{cache._cache_key('loc-test')}.json"
        assert path.exists()

        with _c_ctype_locale():
            result = cache.get("openalex", "works", "loc-test")

        assert result == data
        assert path.exists(), "a readable entry must not be deleted as 'corrupt'"

    def test_get_negative_decodes_utf8_under_c_locale(self, tmp_path, monkeypatch):
        """Same UTF-8 contract for the negative cache: a 404 payload carrying a
        non-ASCII identifier must survive a read under a non-UTF-8 locale."""
        err = {"error": "No paper found for: Müller (François-René)"}
        cache.put_negative("crossref", "works", "müller-2020", err)
        path = cache._neg_path("crossref", "works", "müller-2020")
        assert path.exists()

        with _c_ctype_locale():
            cached = cache.get_negative("crossref", "works", "müller-2020")

        assert cached == err
        assert path.exists(), "a readable negative entry must not be deleted"


# ---------------------------------------------------------------------------
# Negative cache (TTL-bounded)
# ---------------------------------------------------------------------------


class TestNegativeCache:
    def test_get_negative_returns_none_when_absent(self, tmp_path, monkeypatch):
        assert cache.get_negative("openalex", "works", "missing") is None

    def test_put_then_get_negative_returns_payload_without_internals(self, tmp_path, monkeypatch):
        # The agent should see the same {error: ...} shape it would have
        # gotten from a fresh 404 — _expires_at is bookkeeping and must not
        # leak through.
        err = {"error": "No paper found for arXiv ID: bogus"}
        cache.put_negative("arxiv", "papers", "bogus", err)

        cached = cache.get_negative("arxiv", "papers", "bogus")
        assert cached == err
        assert "_expires_at" not in cached

    def test_negative_does_not_collide_with_positive(self, tmp_path, monkeypatch):
        # Sibling _neg/ subdirectory means the same key can hold a positive
        # and a negative entry without one masking the other. Important so
        # that if a previously-not-found DOI later resolves, we can write a
        # positive entry and have cache.get find it even before the negative
        # expires.
        cache.put("openalex", "works", "10.1/x", {"title": "Real"})
        cache.put_negative("openalex", "works", "10.1/x", {"error": "stale"})

        assert cache.get("openalex", "works", "10.1/x") == {"title": "Real"}
        assert cache.get_negative("openalex", "works", "10.1/x") == {"error": "stale"}

    def test_expired_negative_entry_self_heals(self, tmp_path, monkeypatch):
        # Past-its-TTL negative entries must be treated as a cache miss
        # AND removed on read so they don't accumulate forever.
        cache.put_negative(
            "openalex",
            "works",
            "expired-1",
            {"error": "stale"},
            ttl_seconds=-1.0,  # already expired the moment it was written
        )
        assert cache.get_negative("openalex", "works", "expired-1") is None

        # The file is gone, so the next put writes cleanly.
        neg_path = cache._neg_path("openalex", "works", "expired-1")
        assert not neg_path.exists()

    @pytest.mark.parametrize(
        ("key", "raw", "freeze_now"),
        [
            ("junk-1", '{"error": "tru', None),  # truncated JSON
            ("listy-neg", json.dumps([1, 2, 3]), None),  # non-dict JSON
            ("no-ttl", json.dumps({"error": "x"}), None),  # missing _expires_at
            ("bool-ttl-read", json.dumps({"error": "404", "_expires_at": True}), 0.5),
        ],
        ids=["truncated", "non-dict", "missing-expires-at", "boolean-expires-at"],
    )
    def test_malformed_negative_entry_self_heals(self, monkeypatch, key, raw, freeze_now):
        if freeze_now is not None:
            monkeypatch.setattr(cache.time, "time", lambda: freeze_now)
        neg_path = cache._neg_path("arxiv", "papers", key)
        neg_path.parent.mkdir(parents=True, exist_ok=True)
        neg_path.write_text(raw, encoding="utf-8")

        assert cache.get_negative("arxiv", "papers", key) is None
        assert not neg_path.exists()

    def test_get_negative_preserves_underscore_payload_keys(self, tmp_path, monkeypatch):
        """Only the internal _expires_at bookkeeping key is stripped on read —
        caller payload keys that happen to start with '_' (e.g. _canonical_id,
        used elsewhere in the codebase) must round-trip untouched."""
        err = {"error": "not found", "_canonical_id": "10.1/y", "not_found": True}
        cache.put_negative("openalex", "works", "u-keys", err)

        cached = cache.get_negative("openalex", "works", "u-keys")
        assert cached == err
        assert "_expires_at" not in cached

    def test_put_negative_reserves_the_expires_at_key(self, tmp_path, monkeypatch):
        """_expires_at is this module's bookkeeping slot, so a payload carrying it
        has it overwritten on write and stripped on read. No caller does this; the
        test pins the documented behaviour rather than an accident."""
        cache.put_negative("arxiv", "papers", "reserved", {"error": "x", "_expires_at": "mine"})

        cached = cache.get_negative("arxiv", "papers", "reserved")
        assert cached == {"error": "x"}


class TestTtlAndWarm:
    def test_max_age_seconds_evicts_stale_entry(self, tmp_path):
        """A positive entry older than max_age_seconds is treated as a miss
        and unlinked, so a stale citation count or published_doi can't pin
        the cache for an entire session."""
        cache.put("openalex", "works", "10.1/x", {"title": "Stale"})
        path = tmp_path / "openalex" / "works" / f"{cache._cache_key('10.1/x')}.json"
        assert path.exists()
        _backdate(path, 3600)

        assert cache.get("openalex", "works", "10.1/x", max_age_seconds=60) is None
        assert not path.exists(), "stale entry should self-heal on read"

    def test_max_age_seconds_keeps_fresh_entry(self):
        cache.put("openalex", "works", "fresh", {"title": "Fresh"})
        assert cache.get("openalex", "works", "fresh", max_age_seconds=3600) == {"title": "Fresh"}

    def test_warm_writes_when_nothing_is_cached(self):
        cache.warm("crossref", "works", "10.1/x", {"title": "From search"}, max_age_seconds=3600)
        assert cache.get("crossref", "works", "10.1/x") == {"title": "From search"}

    def test_warm_refreshes_an_entry_past_the_ttl(self, tmp_path):
        """Fresher search data replaces a stale record rather than being dropped."""
        cache.put("crossref", "works", "10.1/x", {"title": "Stale"})
        _backdate(tmp_path / "crossref" / "works" / f"{cache._cache_key('10.1/x')}.json", 3600)

        cache.warm("crossref", "works", "10.1/x", {"title": "Fresh"}, max_age_seconds=60)

        assert cache.get("crossref", "works", "10.1/x") == {"title": "Fresh"}

    def test_warm_never_clobbers_a_within_ttl_entry(self):
        """A presence test here would be *stronger* than intended, not weaker."""
        cache.put("crossref", "works", "10.1/x", {"title": "Live", "reference": [1, 2]})

        cache.warm("crossref", "works", "10.1/x", {"title": "From search"}, max_age_seconds=3600)

        assert cache.get("crossref", "works", "10.1/x") == {"title": "Live", "reference": [1, 2]}

    def test_warm_does_not_move_the_hit_counter(self):
        """The probe is not a lookup being served — `count=False`."""
        cache.put("crossref", "works", "10.1/x", {"title": "Live"})
        before = stats.snapshot()["providers"].get("crossref", {}).get("cache_hits", 0)

        cache.warm("crossref", "works", "10.1/x", {"title": "From search"}, max_age_seconds=3600)

        after = stats.snapshot()["providers"].get("crossref", {}).get("cache_hits", 0)
        assert after == before

    def test_entry_at_exactly_max_age_still_hits(self, tmp_path, monkeypatch):
        """`age > max_age_seconds` — an entry aged exactly the TTL is still fresh."""
        cache.put("openalex", "works", "edge", {"title": "Edge"})
        path = tmp_path / "openalex" / "works" / f"{cache._cache_key('edge')}.json"
        now = 1_700_000_000.0
        _backdate(path, 60.0, now=now)
        monkeypatch.setattr(cache.time, "time", lambda: now)

        assert cache.get("openalex", "works", "edge", max_age_seconds=60.0) == {"title": "Edge"}
        assert path.exists(), "an entry exactly at the TTL must not be swept"

        assert cache.get("openalex", "works", "edge", max_age_seconds=59.0) is None
        assert not path.exists()

    def test_negative_entry_at_exactly_its_expiry_is_still_live(self, monkeypatch):
        """`expires_at < time.time()` — an entry at its exact expiry instant is still served."""
        now = 1_700_000_000.0
        monkeypatch.setattr(cache.time, "time", lambda: now)
        cache.put_negative("arxiv", "papers", "edge-neg", {"error": "404"}, ttl_seconds=0.0)

        assert cache.get_negative("arxiv", "papers", "edge-neg") == {"error": "404"}

        monkeypatch.setattr(cache.time, "time", lambda: now + 0.001)
        assert cache.get_negative("arxiv", "papers", "edge-neg") is None
        assert not cache._neg_path("arxiv", "papers", "edge-neg").exists()


class TestInvalidateAndGc:
    def test_invalidate_drops_positive_and_negative(self, tmp_path, monkeypatch):
        """force_refresh drops both halves so a previously-404'd identifier
        can resolve on the retry — a stale negative wouldn't expire for 24h
        on its own."""
        cache.put("openalex", "works", "10.1/x", {"title": "Real"})
        cache.put_negative("openalex", "works", "10.1/x", {"error": "stale"})
        assert cache.get("openalex", "works", "10.1/x") is not None
        assert cache.get_negative("openalex", "works", "10.1/x") is not None

        cache.invalidate("openalex", "works", "10.1/x")

        assert cache.get("openalex", "works", "10.1/x") is None
        assert cache.get_negative("openalex", "works", "10.1/x") is None

    def test_invalidate_is_idempotent(self, tmp_path, monkeypatch):
        """Calling invalidate on a key that has nothing cached is a silent
        no-op so callers don't need to feature-detect."""
        cache.invalidate("openalex", "works", "never-cached")  # must not raise

    def test_gc_sweeps_a_tmp_file_at_exactly_the_cutoff(self, tmp_path, monkeypatch):
        """`st_mtime > cutoff` — a temp exactly at the cutoff age is swept, and one
        a hair younger is not."""
        stale = tmp_path / "ns" / "ent" / "a.tmp"
        stale.parent.mkdir(parents=True)
        stale.write_text("x")
        fresh = tmp_path / "ns" / "ent" / "b.tmp"
        fresh.write_text("x")

        now = 1_700_000_000.0
        _backdate(stale, 3600.0, now=now)
        _backdate(fresh, 3599.0, now=now)
        monkeypatch.setattr(cache.time, "time", lambda: now)

        assert cache.gc_orphan_tmp_files(max_age_seconds=3600.0) == 1
        assert not stale.exists()
        assert fresh.exists()

    def test_gc_orphan_tmp_files_removes_old_tmps(self, tmp_path):
        """Killed writers leave .tmp siblings around forever; the startup
        sweep cleans up files older than the threshold while leaving canonical
        .json and recent .tmp files alone."""
        cache.put("openalex", "works", "k", {"x": 1})
        json_path = tmp_path / "openalex" / "works" / f"{cache._cache_key('k')}.json"
        assert json_path.exists()

        orphan = tmp_path / "openalex" / "works" / "leftover.foo.tmp"
        orphan.write_text("garbage")
        _backdate(orphan, 7200)

        fresh = tmp_path / "biorxiv" / "papers" / "fresh.bar.tmp"
        fresh.parent.mkdir(parents=True, exist_ok=True)
        fresh.write_text("from a live writer")

        removed = cache.gc_orphan_tmp_files()

        assert removed == 1, f"expected to sweep one orphan, got {removed}"
        assert not orphan.exists(), "stale orphan must be unlinked"
        assert fresh.exists(), "live-writer's tmp must NOT be touched"
        assert json_path.exists(), "canonical entry must survive the sweep"

    def test_gc_orphan_tmp_files_no_cache_dir(self, tmp_path, monkeypatch):
        """First boot has no .cache yet; sweep must not error."""
        nonexistent = tmp_path / "does-not-exist"
        monkeypatch.setattr(cache, "CACHE_ROOT", nonexistent)
        assert cache.gc_orphan_tmp_files() == 0

    def test_gc_expired_negatives_removes_expired_and_corrupt_entries(self, tmp_path, monkeypatch):
        """Startup GC sweeps expired and corrupt `_neg/*.json` files while keeping
        live negative entries and positive entries intact."""
        now = 1_700_000_000.0
        monkeypatch.setattr(cache.time, "time", lambda: now)

        cache.put("openalex", "works", "pos-1", {"id": "W1"})
        cache.put_negative("openalex", "works", "live-neg", {"error": "404"}, ttl_seconds=60.0)
        cache.put_negative("openalex", "works", "edge-neg", {"error": "404"}, ttl_seconds=0.0)
        cache.put_negative("arxiv", "papers", "expired-neg", {"error": "404"}, ttl_seconds=-1.0)

        corrupt_path = cache._neg_path("crossref", "works", "corrupt-neg")
        corrupt_path.parent.mkdir(parents=True, exist_ok=True)
        corrupt_path.write_text("{truncated", encoding="utf-8")

        bool_ttl_path = cache._neg_path("biorxiv", "papers", "bool-ttl")
        bool_ttl_path.parent.mkdir(parents=True, exist_ok=True)
        bool_ttl_path.write_text(
            json.dumps({"error": "404", "_expires_at": True}), encoding="utf-8"
        )

        removed = cache.gc_expired_negatives()
        assert removed == 3
        assert cache.get("openalex", "works", "pos-1") == {"id": "W1"}
        assert cache.get_negative("openalex", "works", "live-neg") == {"error": "404"}
        assert cache.get_negative("openalex", "works", "edge-neg") == {"error": "404"}
        assert not cache._neg_path("arxiv", "papers", "expired-neg").exists()
        assert not corrupt_path.exists()
        assert not bool_ttl_path.exists()

    def test_gc_expired_positives_sweeps_stale_entries_and_skips_unbounded_entities(
        self, tmp_path, monkeypatch
    ):
        """Startup GC sweeps positive `.json` entries strictly older than
        `max_age_seconds` while preserving fresh/exact-boundary entries, negative
        entries, `__search_index__`, and unbounded JSON entities (`sections`,
        `doi_index`)."""
        now = 1_700_000_000.0
        max_age = 30 * 86400.0
        monkeypatch.setattr(cache.time, "time", lambda: now)

        cache.put("openalex", "works", "stale-1", {"id": "W1"})
        stale_path = cache._entry_path("openalex", "works", "stale-1")
        _backdate(stale_path, max_age + 1.0, now=now)

        cache.put("crossref", "works", "edge-1", {"DOI": "10.1/edge"})
        edge_path = cache._entry_path("crossref", "works", "edge-1")
        _backdate(edge_path, max_age, now=now)

        cache.put("arxiv", "papers", "fresh-1", {"id": "2301.00001"})
        fresh_path = cache._entry_path("arxiv", "papers", "fresh-1")
        _backdate(fresh_path, 3600.0, now=now)

        # Unbounded entities (`sections` and `doi_index`) must never be swept by age.
        cache.put("arxiv", "sections", "sec-1", {"sections": []})
        sec_path = cache._entry_path("arxiv", "sections", "sec-1")
        _backdate(sec_path, max_age * 10, now=now)

        cache.put("acl_anthology", "doi_index", "meta", {"fetched_at": 1.0, "registrants": []})
        idx_path = cache._entry_path("acl_anthology", "doi_index", "meta")
        _backdate(idx_path, max_age * 10, now=now)

        # Any `.json` under `__search_index__` must also be untouched.
        search_json = tmp_path / "__search_index__" / "sub" / "meta.json"
        search_json.parent.mkdir(parents=True)
        search_json.write_text("{}", encoding="utf-8")
        _backdate(search_json, max_age * 10, now=now)

        removed = cache.gc_expired_positives()
        assert removed == 1
        assert not stale_path.exists()
        assert edge_path.exists()
        assert fresh_path.exists()
        assert sec_path.exists()
        assert idx_path.exists()
        assert search_json.exists()


# ---------------------------------------------------------------------------
# cached_lookup — the shared "force_refresh -> outer check -> single-flight ->
# inner re-check" protocol that every provider getter used to hand-roll.
# ---------------------------------------------------------------------------


class TestCachedLookup:
    @staticmethod
    def _lookup(
        fetch,
        *,
        sf=None,
        namespace="openalex",
        entity="works",
        canonical="10.1/x",
        positive_ttl=999.0,
        force_refresh=False,
        sf_key=None,
    ):
        return cache.cached_lookup(
            single_flight=sf or singleflight.SingleFlight(),
            namespace=namespace,
            entity=entity,
            canonical=canonical,
            positive_ttl=positive_ttl,
            fetch=fetch,
            force_refresh=force_refresh,
            sf_key=sf_key,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("seed", "expected"),
        [
            (cache.put, {"id": "W1"}),
            (cache.put_negative, {"error": "404"}),
        ],
        ids=["positive", "negative"],
    )
    async def test_cached_lookup_serves_hit_without_fetch(self, seed, expected):
        seed("openalex", "works", "10.1/x", expected)
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            return {"id": "fetched"}

        assert await self._lookup(fetch) == expected
        assert calls == 0, "a cache hit must short-circuit before fetch"

    @pytest.mark.asyncio
    async def test_cached_lookup_force_refresh_invalidates_then_fetches(self):
        cache.put("openalex", "works", "10.1/x", {"id": "stale"})
        cache.put_negative("openalex", "works", "10.1/x", {"error": "old 404"})

        async def fetch():
            return {"id": "fresh"}

        out = await self._lookup(fetch, force_refresh=True)
        assert out == {"id": "fresh"}
        assert cache.get_negative("openalex", "works", "10.1/x") is None

    @pytest.mark.asyncio
    async def test_cached_lookup_coalesces_concurrent_callers(self):
        sf = singleflight.SingleFlight()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            data = {"id": "W1"}
            cache.put("openalex", "works", "10.1/x", data)
            return data

        results = await asyncio.gather(*(self._lookup(fetch, sf=sf) for _ in range(5)))
        assert calls == 1, "single-flight must coalesce 5 concurrent callers into one fetch"
        assert all(r == {"id": "W1"} for r in results)

    @pytest.mark.asyncio
    async def test_cached_lookup_returns_independent_copies(self):
        """In-batch single-flight followers must NOT alias the leader's dict."""
        sf = singleflight.SingleFlight()

        async def fetch():
            await asyncio.sleep(0.01)
            data = {"id": "W1", "nested": {"k": "v"}}
            cache.put("openalex", "works", "10.1/x", data)
            return data

        a, b, c = await asyncio.gather(*(self._lookup(fetch, sf=sf) for _ in range(3)))
        assert a is not b and b is not c, "each caller must get its own object"
        a["mutated"] = True
        a["nested"]["k"] = "changed"
        assert "mutated" not in b and "mutated" not in c
        assert b["nested"]["k"] == "v", "nested mutation must not leak across callers"
        assert cache.get("openalex", "works", "10.1/x")["nested"]["k"] == "v"

    @pytest.mark.asyncio
    async def test_cached_lookup_uses_custom_single_flight_key(self):
        """A tuple sf_key keeps distinct sub-fetches for one canonical id apart."""
        sf = singleflight.SingleFlight()
        order = []

        async def make(kind):
            async def fetch():
                order.append(kind)
                await asyncio.sleep(0.01)
                return {"kind": kind}

            return await self._lookup(
                fetch, sf=sf, namespace="opencitations", entity=kind, sf_key=(kind, "10.1/x")
            )

        refs, cites = await asyncio.gather(make("references"), make("citations"))
        assert refs == {"kind": "references"}
        assert cites == {"kind": "citations"}
        assert sorted(order) == ["citations", "references"], "distinct keys must not coalesce"

    @pytest.mark.asyncio
    async def test_cached_lookup_refetches_once_the_positive_ttl_expires(self, tmp_path):
        """positive_ttl is wired through to get()'s max_age_seconds."""
        cache.put("openalex", "works", "10.1/x", {"id": "stale"})
        _backdate(tmp_path / "openalex" / "works" / f"{cache._cache_key('10.1/x')}.json", 3600)

        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            cache.put("openalex", "works", "10.1/x", {"id": "fresh"})
            return {"id": "fresh"}

        assert await self._lookup(fetch, positive_ttl=60.0) == {"id": "fresh"}
        assert calls == 1, "an entry past positive_ttl must not be served"

        assert await self._lookup(fetch, positive_ttl=3600.0) == {"id": "fresh"}
        assert calls == 1

    @pytest.mark.asyncio
    async def test_cached_lookup_propagates_fetch_failure_and_caches_nothing(self):
        """A raising fetch reaches the caller, caches nothing, and frees the slot."""
        sf = singleflight.SingleFlight()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            raise RuntimeError("upstream exploded")

        for _ in range(2):
            with pytest.raises(RuntimeError, match="upstream exploded"):
                await self._lookup(fetch, sf=sf)

        assert calls == 2, "a failure must not be cached in the single-flight slot"
        assert cache.get("openalex", "works", "10.1/x") is None
        assert cache.get_negative("openalex", "works", "10.1/x") is None

    @pytest.mark.asyncio
    async def test_cached_lookup_inner_recheck_spares_a_promoted_follower(self):
        """When a leader is cancelled after writing the cache, the promoted follower's
        in-slot re-check avoids a duplicate upstream call."""
        sf = singleflight.SingleFlight()
        calls = 0
        wrote = asyncio.Event()
        may_write = asyncio.Event()

        async def fetch():
            nonlocal calls
            calls += 1
            if calls > 1:
                return {"id": "re-fetched"}
            await may_write.wait()
            cache.put("openalex", "works", "10.1/x", {"id": "from-the-leader"})
            wrote.set()
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

        leader = asyncio.create_task(self._lookup(fetch, sf=sf))
        await asyncio.sleep(0)
        follower = asyncio.create_task(self._lookup(fetch, sf=sf))
        await asyncio.sleep(0)

        may_write.set()
        await wrote.wait()
        leader.cancel()
        result = await asyncio.wait_for(follower, timeout=5)

        assert result == {"id": "from-the-leader"}
        assert calls == 1, "the promoted follower must read the leader's entry, not re-fetch"


class TestCacheWriteFailureIsAbsorbed:
    """``cache.put`` absorbs both disk failures (``OSError``) and lone-surrogate
    encoding errors (``UnicodeEncodeError``) instead of crashing an MCP tool
    after an upstream fetch already succeeded."""

    SURROGATE = json.loads(r'{"title": "bad \ud800 surrogate"}')

    @pytest.fixture
    def write_failure_payload(self, request):
        if request.param == "full_disk":
            request.getfixturevalue("full_disk")
            return {"title": "Fetched"}
        return self.SURROGATE

    @pytest.mark.parametrize("write_failure_payload", ["full_disk", "surrogate"], indirect=True)
    def test_put_and_put_negative_return_false_and_count_failure(self, write_failure_payload):
        stats.reset()
        assert cache.put("arxiv", "papers", "2301.00001", write_failure_payload) is False
        assert cache.put_negative("arxiv", "papers", "missing", write_failure_payload) is False
        assert stats.snapshot()["providers"]["arxiv"]["cache_write_failures"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write_failure_payload", ["full_disk", "surrogate"], indirect=True)
    async def test_a_lookup_still_returns_its_data(self, write_failure_payload):
        async def fetch():
            cache.put("arxiv", "papers", "2301.00001", write_failure_payload)
            return write_failure_payload

        result = await cache.cached_lookup(
            single_flight=singleflight.SingleFlight(),
            namespace="arxiv",
            entity="papers",
            canonical="2301.00001",
            positive_ttl=999.0,
            fetch=fetch,
        )
        assert result == write_failure_payload

    def test_put_succeeds_normally(self):
        assert cache.put("arxiv", "papers", "2301.00001", {"title": "T"}) is True
        assert cache.get("arxiv", "papers", "2301.00001") == {"title": "T"}

    def test_other_errors_still_propagate(self, monkeypatch):
        def boom(*a, **kw):
            raise ValueError("a real bug")

        monkeypatch.setattr(atomic, "write_text", boom)
        with pytest.raises(ValueError, match="a real bug"):
            cache.put("arxiv", "papers", "x", {"a": 1})

    def test_surrogate_leaves_nothing_half_written(self, tmp_path):
        cache.put("arxiv", "papers", "2301.00001", self.SURROGATE)

        assert cache.get("arxiv", "papers", "2301.00001") is None
        assert list(tmp_path.rglob("*.tmp")) == []
        assert list(tmp_path.rglob("*.json")) == []


class TestCoalesceNegativeAndBatch:
    @pytest.mark.asyncio
    async def test_negative_cached_lookup_short_circuits_and_force_refreshes(self):
        sf = singleflight.SingleFlight()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            err = {"error": "missing", "not_found": True}
            cache.put_negative("pmc", "jats", "k1", err, ttl_seconds=60.0)
            return err

        first = await cache.cached_lookup(
            single_flight=sf, namespace="pmc", entity="jats", canonical="k1", fetch=fetch
        )
        second = await cache.cached_lookup(
            single_flight=sf, namespace="pmc", entity="jats", canonical="k1", fetch=fetch
        )
        assert first == second == {"error": "missing", "not_found": True}
        assert first is not second
        assert calls == 1
        assert stats.snapshot()["providers"].get("pmc", {}).get("cache_misses", 0) == 0

        third = await cache.cached_lookup(
            single_flight=sf,
            namespace="pmc",
            entity="jats",
            canonical="k1",
            fetch=fetch,
            force_refresh=True,
        )
        assert third == first
        assert calls == 2

    def test_partition_batch_splits_live_expired_invalid_negative_and_refresh(self):
        cache.put("openalex", "works", "live", {"ok": True})
        cache.put("openalex", "works", "invalid", {"ok": False})
        cache.put("openalex", "works", "expired", {"ok": True})
        _backdate(cache._entry_path("openalex", "works", "expired"), 3600.0)
        cache.put_negative("openalex", "works", "neg", {"error": "404", "not_found": True})

        keys = ["live", "invalid", "expired", "neg", "miss"]
        resolved, misses = cache.partition_batch(
            "openalex",
            "works",
            keys,
            positive_ttl=60.0,
            validate=lambda d: bool(d.get("ok")),
        )
        assert resolved == {"live": {"ok": True}, "neg": {"error": "404", "not_found": True}}
        assert misses == ["invalid", "expired", "miss"]

        resolved_refresh, misses_refresh = cache.partition_batch(
            "openalex", "works", ["live", "neg"], positive_ttl=60.0, force_refresh=True
        )
        assert resolved_refresh == {}
        assert misses_refresh == ["live", "neg"]
        assert cache.get("openalex", "works", "live") is None
        assert cache.get_negative("openalex", "works", "neg") is None
