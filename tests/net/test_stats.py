"""Counter, discovery and DEBUG_REQUESTS tests for ``stats``.

Wired into cache, the PDF write path and the per-provider throttles; these
tests confirm the counters move when the underlying paths fire, that the
snapshot files every row under the provider's own namespace, and that the
debug-logging gate respects DEBUG_REQUESTS at runtime so an operator can flip
it without restarting the server.
"""

import importlib
import pkgutil
import sys
from collections import Counter
from typing import Any

import pytest
from hypothesis import given, strategies as st

import academic_tools_mcp
from academic_tools_mcp.net import stats
from academic_tools_mcp.store import cache, singleflight


def _all_package_modules():
    """Every module in the package, imported. The suite imports most of them
    anyway; this makes the discovery tests below exhaustive rather than
    dependent on what ran first."""
    modules = []
    for info in pkgutil.walk_packages(
        academic_tools_mcp.__path__, prefix=f"{academic_tools_mcp.__name__}."
    ):
        modules.append(importlib.import_module(info.name))
    return modules


def _module_gaps() -> dict[str, Any]:
    """``{module name: its SubGap}`` across the whole package, by attribute scan.

    Reads every attribute rather than a fixed name, so a provider that calls its
    gap something other than ``_search_gap`` is still held to the same rule.
    """
    from academic_tools_mcp.net.throttle import SubGap

    found = {}
    for module in _all_package_modules():
        for name, value in vars(module).items():
            if isinstance(value, SubGap):
                found[f"{module.__name__}.{name}"] = value
    return found


def _module_throttles() -> dict[str, Any]:
    """``{module name: its shared Throttle}`` across the whole package."""
    found = {}
    for module in _all_package_modules():
        throttle = getattr(module, "_throttle", None)
        if hasattr(throttle, "pending") and hasattr(throttle, "namespace"):
            found[module.__name__] = throttle
    return found


class TestCounters:
    def test_a_serve_from_cache_counts_a_hit(self):
        assert cache.get("openalex", "works", "k1") is None
        snap = stats.snapshot()["providers"].get("openalex", {})
        assert snap.get("cache_misses", 0) == 0, (
            "a bare read that finds nothing went nowhere — it is not a miss"
        )

        cache.put("openalex", "works", "k1", {"title": "X"})
        assert cache.get("openalex", "works", "k1") is not None
        snap = stats.snapshot()["providers"]["openalex"]
        assert snap["cache_hits"] == 1
        assert snap.get("cache_misses", 0) == 0

    def test_count_false_suppresses_the_hit_counter(self):
        """A warming probe reads to decide whether to overwrite; it is not a
        lookup being served, so it must not show up as one."""
        cache.put("probe", "things", "present", {"a": 1})
        cache.get("probe", "things", "present", count=False)
        cache.get("probe", "things", "absent", count=False)

        assert stats.snapshot()["providers"].get("probe", {}) == {}

    @pytest.mark.asyncio
    async def test_a_miss_is_counted_where_the_fetch_happens(self):
        """``cache_misses`` means "went upstream", so it is booked by the one
        thing that knows: the branch about to call ``fetch``. Counting it in
        ``get`` instead billed a miss for every negative-cache hit and every
        lookup of purely local data."""
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            cache.put("openalex", "works", "k2", {"title": "X"})
            return {"title": "X"}

        async def lookup():
            return await cache.cached_lookup(
                single_flight=singleflight.SingleFlight(),
                namespace="openalex",
                entity="works",
                canonical="k2",
                positive_ttl=3600.0,
                fetch=fetch,
            )

        await lookup()
        await lookup()

        assert calls == 1
        snap = stats.snapshot()["providers"]["openalex"]
        assert snap["cache_misses"] == 1, snap
        assert snap["cache_hits"] == 1, snap

    @pytest.mark.asyncio
    async def test_a_negative_hit_is_not_also_a_miss(self):
        """The whole point of the negative cache is that a known-bad identifier
        stops costing upstream calls; billing each one a miss hid that."""
        cache.put_negative("openalex", "works", "gone", {"error": "404"})

        async def fetch():
            raise AssertionError("must be served from the negative cache")

        for _ in range(3):
            await cache.cached_lookup(
                single_flight=singleflight.SingleFlight(),
                namespace="openalex",
                entity="works",
                canonical="gone",
                positive_ttl=3600.0,
                fetch=fetch,
            )

        snap = stats.snapshot()["providers"]["openalex"]
        assert snap["negative_hits"] == 3, snap
        assert snap.get("cache_misses", 0) == 0, snap

    @pytest.mark.asyncio
    async def test_stale_eviction_counts_as_miss(self, tmp_path):
        """A TTL-evicted entry sends us back upstream, so it must look identical
        to a never-cached miss — that is how TTL pressure stays visible."""
        import os

        cache.put("biorxiv", "papers", "k", {"x": 1})
        path = tmp_path / "biorxiv" / "papers" / f"{cache._cache_key('k')}.json"
        old = path.stat().st_mtime - 9999
        os.utime(path, (old, old))

        async def fetch():
            return {"x": 2}

        result = await cache.cached_lookup(
            single_flight=singleflight.SingleFlight(),
            namespace="biorxiv",
            entity="papers",
            canonical="k",
            positive_ttl=60.0,
            fetch=fetch,
        )
        assert result == {"x": 2}
        assert stats.snapshot()["providers"]["biorxiv"]["cache_misses"] == 1

    def test_negative_hit_counter(self):
        cache.put_negative("arxiv", "papers", "bogus", {"error": "404"})
        assert cache.get_negative("arxiv", "papers", "bogus") == {"error": "404"}
        assert stats.snapshot()["providers"]["arxiv"]["negative_hits"] == 1

    def test_reset_clears_counters(self):
        cache.put("openalex", "works", "k", {"x": 1})
        cache.get("openalex", "works", "k")
        assert stats.snapshot()["providers"]["openalex"]["cache_hits"] == 1

        stats.reset()

        # An `or` over two ways of passing would make this test unfailable:
        # the row may survive (in_flight is recomputed from live module state)
        # but the counter itself must be gone, not merely absent-by-default.
        row = stats.snapshot()["providers"].get("openalex", {})
        assert "cache_hits" not in row, row

    @given(
        st.lists(
            st.tuples(
                st.sampled_from(["arxiv", "openalex", "probe"]),
                st.sampled_from(["cache_hits", "http_calls"]),
            ),
            max_size=40,
        )
    )
    def test_every_increment_is_reflected_exactly_once(self, events):
        """The counter for each (provider, metric) is the number of ``incr``
        calls for it — no double counting, no cross-key leakage."""
        stats.reset()
        for provider, metric in events:
            stats.incr(provider, metric)

        expected = Counter(events)
        providers = stats.snapshot()["providers"]
        for (provider, metric), count in expected.items():
            assert providers[provider][metric] == count
        for provider, row in providers.items():
            for metric, value in row.items():
                if metric == "in_flight":
                    continue
                assert value == expected[(provider, metric)]


class TestSnapshot:
    def test_includes_in_flight_from_the_live_throttle(self, monkeypatch):
        """In-flight pending counts come from each provider module's shared
        ``throttle.pending`` count, not from the cumulative counters."""
        from academic_tools_mcp.providers import arxiv

        monkeypatch.setattr(arxiv._throttle, "pending", 3)
        assert stats.snapshot()["providers"]["arxiv"]["in_flight"] == 3

    def test_in_flight_lands_in_the_row_holding_that_providers_counters(self, monkeypatch):
        """One row per provider. Keying in-flight off anything but the
        throttle's own namespace splits a provider across two rows, and an
        operator reading the hit rate of a module sees half its story."""
        from academic_tools_mcp import openaccess

        stats.incr(openaccess.NAMESPACE, "cache_hits")
        monkeypatch.setattr(openaccess._throttle, "pending", 2)

        row = stats.snapshot()["providers"][openaccess.NAMESPACE]
        assert row == {"cache_hits": 1, "in_flight": 2}

    def test_reports_which_env_file_won(self, monkeypatch, tmp_path):
        """``config.ENV_FILE`` is otherwise unobservable.

        An operator debugging "my CACHE_DIR isn't taking effect" needs to know
        which of the candidate files the process actually read — from an
        installed wheel that is rarely the one they just edited. Reported as a
        string: a ``Path`` is not JSON-serialisable, and this rides the MCP
        boundary.
        """
        from academic_tools_mcp.util import config

        monkeypatch.setattr(config, "ENV_FILE", tmp_path / "chosen.env")
        assert stats.snapshot()["env_file"] == str(tmp_path / "chosen.env")

    def test_env_file_is_null_when_no_file_was_found(self, monkeypatch):
        from academic_tools_mcp.util import config

        monkeypatch.setattr(config, "ENV_FILE", None)
        assert stats.snapshot()["env_file"] is None

    def test_rows_are_copies(self):
        """The snapshot is a report, not a handle: an operator printing it,
        or a caller stripping a key before logging, must not edit the live
        counters."""
        stats.incr("probe", "http_calls")

        snap = stats.snapshot()
        snap["providers"]["probe"]["http_calls"] = 999
        snap["providers"]["injected"] = {"http_calls": 1}

        providers = stats.snapshot()["providers"]
        assert providers["probe"]["http_calls"] == 1
        assert "injected" not in providers

    def test_does_not_import_modules_to_sample_them(self, monkeypatch):
        """``snapshot()`` is an operator's read. Importing a provider in order
        to measure it would make that read side-effectful — and would report
        in-flight rows for providers the process has never used."""
        name = "academic_tools_mcp.providers.wikipedia"
        importlib.import_module(name)
        monkeypatch.delitem(sys.modules, name)

        providers = stats.snapshot()["providers"]

        assert name not in sys.modules, "snapshot() imported a module to sample it"
        assert "wikipedia" not in providers


class TestPacerDiscovery:
    """``snapshot()`` and the conftest reset fixture both find pacing gates by
    scanning imported modules. A gate missed by that scan silently reports
    no in-flight and, worse, leaks pending state between tests.
    """

    def test_every_module_throttle_is_discovered(self):
        expected = _module_throttles()
        assert expected, "no throttled modules found — the scan is broken"

        found = {t.namespace for t in stats.pacers()}
        for module_name, throttle in expected.items():
            assert throttle.namespace in found, f"{module_name} is not sampled by stats.pacers()"

    def test_throttle_namespace_matches_the_modules_cache_namespace(self):
        """The invariant the snapshot's keying rests on: a throttle filed under
        a different string than the module's cache writes splits one provider
        into two rows."""
        checked = 0
        for module_name, throttle in _module_throttles().items():
            namespace = getattr(sys.modules[module_name], "NAMESPACE", None)
            if namespace is None:
                continue
            checked += 1
            assert throttle.namespace == namespace, module_name
        assert checked >= 8, f"only {checked} providers checked — discovery regressed"

    def test_throttle_label_matches_the_modules_label(self):
        """``error_dict`` prefers the throttle's ``label`` over its own
        argument, so a module whose two spellings disagree names itself one way
        under backpressure and another everywhere else."""
        checked = 0
        for module_name, throttle in _module_throttles().items():
            label = getattr(sys.modules[module_name], "LABEL", None)
            assert label is not None, f"{module_name} has a throttle but no LABEL"
            checked += 1
            assert throttle.label == label, module_name
        assert checked >= 8, f"only {checked} providers checked — discovery regressed"

    def test_a_second_throttle_on_a_module_is_discovered(self, monkeypatch):
        """Discovery matches the type, not the attribute name ``throttle``.

        A module that paces one endpoint apart from the rest (crossref's search
        gate is the standing candidate) would otherwise hold a throttle that no
        test ever resets and no snapshot ever samples.
        """
        from academic_tools_mcp.net.throttle import Throttle
        from academic_tools_mcp.providers import wikipedia

        second = Throttle(
            namespace=wikipedia.NAMESPACE,
            label="Wikipedia search",
            max_concurrent=1,
            min_gap_seconds=0.0,
        )
        monkeypatch.setattr(wikipedia, "_search_throttle", second, raising=False)

        assert any(t is second for t in stats.pacers())

    def test_in_flight_sums_every_throttle_in_the_namespace(self, monkeypatch):
        """Two throttles, one row: assigning instead of summing would report
        whichever the scan reached last and hide the other's traffic."""
        from academic_tools_mcp.net.throttle import Throttle
        from academic_tools_mcp.providers import wikipedia

        second = Throttle(
            namespace=wikipedia.NAMESPACE,
            label="Wikipedia search",
            max_concurrent=1,
            min_gap_seconds=0.0,
        )
        second.pending = 2
        monkeypatch.setattr(wikipedia, "_search_throttle", second, raising=False)
        monkeypatch.setattr(wikipedia._throttle, "pending", 3)

        assert stats.snapshot()["providers"][wikipedia.NAMESPACE]["in_flight"] == 5

    def test_yields_each_instance_once(self):
        """Deduped by identity: a throttle re-exported into a second module
        would otherwise be reset twice and counted twice."""
        namespaces = [id(t) for t in stats.pacers()]
        assert len(namespaces) == len(set(namespaces))

    def test_every_module_sub_gap_is_discovered(self):
        """The half the scan used to miss.

        A ``SubGap`` answers to its throttle's ``max_pending`` but held its own
        loop-bound lock, and before it joined this scan each provider needed a
        hand-written reset wrapper that only crossref's was ever exercised.
        """
        expected = _module_gaps()
        assert expected, "no sub-gaps found — the scan is broken"

        found = {id(gate) for gate in stats.pacers()}
        for name, gap in expected.items():
            assert id(gap) in found, f"{name} is not sampled by stats.pacers()"

    def test_a_sub_gap_reports_its_throttles_namespace(self):
        """What lets one row hold both gates rather than inventing a second."""
        for name, gap in _module_gaps().items():
            assert gap.namespace == gap.throttle.namespace, name

    def test_in_flight_counts_a_caller_queued_on_a_sub_gap(self, monkeypatch):
        """The number `max_pending` gates on is `throttle.pending + gap.pending`,
        so reporting only the first understated exactly the pressure an operator
        opens this tool to diagnose."""
        from academic_tools_mcp.providers import openalex

        monkeypatch.setattr(openalex._throttle, "pending", 1)
        monkeypatch.setattr(openalex._search_gap, "pending", 2)

        assert stats.snapshot()["providers"][openalex.NAMESPACE]["in_flight"] == 3

    def test_a_module_level_mock_is_not_mistaken_for_a_throttle(self, monkeypatch):
        """The scan reads arbitrary module attributes, and a MagicMock answers
        ``hasattr`` for anything — so shape-matching would file rows under a
        mock and blow up summing its ``pending``."""
        from unittest.mock import MagicMock

        from academic_tools_mcp.providers import wikipedia

        monkeypatch.setattr(wikipedia, "_probe_client", MagicMock(), raising=False)

        providers = stats.snapshot()["providers"]

        assert all(isinstance(name, str) for name in providers)
        assert all(isinstance(row.get("in_flight", 0), int) for row in providers.values())


class TestDebugRequests:
    @pytest.mark.parametrize(
        "flag,expected",
        [
            ("1", True),
            ("true", True),
            ("YES", True),
            ("on", True),
            # A trailing space in a .env line is a typo, not a request to
            # silently disable the flag the operator just set.
            (" 1 ", True),
            ("0", False),
            ("", False),
            ("nope", False),
        ],
    )
    def test_flag_parsing(self, monkeypatch, capsys, flag, expected):
        monkeypatch.setenv("DEBUG_REQUESTS", flag)
        stats.log_request("arxiv", "https://example/q", 0.1)
        assert bool(capsys.readouterr().err) is expected

    def test_unset_is_off(self, monkeypatch, capsys):
        monkeypatch.delenv("DEBUG_REQUESTS", raising=False)
        stats.log_request("arxiv", "https://example/q", 0.1)
        assert capsys.readouterr().err == ""

    def test_log_request_writes_to_stderr_when_enabled(self, monkeypatch, capsys):
        monkeypatch.setenv("DEBUG_REQUESTS", "1")
        stats.log_request("arxiv", "https://example/q", 0.123)
        captured = capsys.readouterr()
        # MCP servers speak JSON-RPC on stdout; logs must go to stderr only.
        assert captured.out == ""
        assert "arxiv" in captured.err
        assert "https://example/q" in captured.err
        assert "0.123" in captured.err

    def test_log_request_silent_when_disabled(self, monkeypatch, capsys):
        monkeypatch.delenv("DEBUG_REQUESTS", raising=False)
        stats.log_request("arxiv", "https://example/q", 0.123)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""


class TestQuota:
    """The budget no pacing can stretch, and what lets the throttle refuse early."""

    def test_records_and_reports_a_budget(self):
        stats.record_quota("openalex", limit=1000, remaining=962, reset_seconds=80163.0)

        row = stats.snapshot()["providers"]["openalex"]["quota"]

        assert row["limit"] == 1000
        assert row["remaining"] == 962
        assert row["resets_in_seconds"] == pytest.approx(80163.0, abs=5)

    def test_a_provider_advertising_nothing_records_nothing(self):
        """An all-null row would claim a budget nobody published."""
        stats.record_quota("arxiv", limit=None, remaining=None, reset_seconds=None)

        assert "quota" not in stats.snapshot()["providers"].get("arxiv", {})
        assert stats.quota_refusal("arxiv") is None

    def test_a_later_response_replaces_the_earlier_budget(self):
        stats.record_quota("openalex", limit=1000, remaining=500, reset_seconds=100.0)
        stats.record_quota("openalex", limit=1000, remaining=499, reset_seconds=99.0)

        assert stats.snapshot()["providers"]["openalex"]["quota"]["remaining"] == 499

    def test_remaining_credit_does_not_refuse(self):
        stats.record_quota("openalex", limit=1000, remaining=1, reset_seconds=100.0)

        assert stats.quota_refusal("openalex") is None

    def test_a_spent_budget_refuses_until_it_refills(self):
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)

        refusal = stats.quota_refusal("openalex")

        assert refusal is not None
        wait, limit = refusal
        assert 0 < wait <= 100.0
        assert limit == 1000

    def test_an_elapsed_deadline_stops_refusing(self):
        """The refusal must lift itself, or one window bricks the provider."""
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=-1.0, refused=True)

        assert stats.quota_refusal("openalex") is None

    def test_a_spent_budget_with_no_refill_instant_does_not_refuse(self):
        """No deadline means the refusal could never lift, so it must not start."""
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=None, refused=True)

        assert stats.quota_refusal("openalex") is None
        assert stats.snapshot()["providers"]["openalex"]["quota"]["resets_in_seconds"] is None

    def test_an_advertised_empty_budget_alone_does_not_refuse(self):
        """A header is an advertisement; only a 429 is the observation that blocks.

        OpenAlex meters credits, and its singleton and autocomplete endpoints spend
        none — so a spent credit budget must not brick the free path.
        """
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0)

        assert stats.quota_refusal("openalex") is None
        # Still reported to the operator, though it does not gate.
        assert stats.snapshot()["providers"]["openalex"]["quota"]["remaining"] == 0

    def test_a_refusal_with_budget_left_does_not_lock_out_the_window(self):
        """A 429 from a momentary rate burst is not a spent budget.

        Regression: blocking on `refused` alone locked the provider out until the
        *budget* window refilled — hours — over a burst that a short retry clears.
        """
        stats.record_quota(
            "openalex", limit=10000, remaining=9000, reset_seconds=24000.0, refused=True
        )

        assert stats.quota_refusal("openalex") is None

    def test_an_unseen_provider_never_refuses(self):
        assert stats.quota_refusal("never-heard-of-it") is None

    def test_reset_drops_the_quota(self):
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)

        stats.reset()

        assert stats.quota_refusal("openalex") is None
        assert "quota" not in stats.snapshot()["providers"].get("openalex", {})

    def test_a_quota_row_coexists_with_counters(self):
        stats.incr("openalex", "http_calls")
        stats.record_quota("openalex", limit=1000, remaining=962, reset_seconds=100.0)

        row = stats.snapshot()["providers"]["openalex"]

        assert row["http_calls"] == 1
        assert row["quota"]["remaining"] == 962

    def test_resets_in_seconds_never_goes_negative(self):
        stats.record_quota("openalex", limit=1000, remaining=5, reset_seconds=-30.0)

        row = stats.snapshot()["providers"]["openalex"]["quota"]

        assert row["resets_in_seconds"] == 0.0
