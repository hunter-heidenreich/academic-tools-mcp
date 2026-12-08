"""Tests for the shared ``Throttle`` primitive.

The per-provider gating (burst cap -> concurrency semaphore -> inter-start
gap-lock -> stats) used to be copy-pasted into every provider module. It now
lives once in ``academic_tools_mcp.net.throttle.Throttle`` and each provider holds
a configured instance. These tests exercise the class directly so the behaviour
is verified in one place instead of five near-identical per-provider copies.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from academic_tools_mcp.net import http, stats
from academic_tools_mcp.net.throttle import _MAX_TRACKED_HOSTS, SubGap, Throttle


def _make(**overrides) -> Throttle:
    kwargs = {
        "namespace": "testprovider",
        "label": "TestProvider",
        "max_concurrent": 4,
        "min_gap_seconds": 0.0,
        "max_pending": 5,
    }
    kwargs.update(overrides)
    return Throttle(**kwargs)


async def _until(predicate: Callable[[], bool], *, limit_seconds: float = 1.0) -> None:
    """Yield to the loop until ``predicate`` holds. Fails rather than hanging."""
    deadline = time.monotonic() + limit_seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0)


class TestSlotPacingAndConcurrency:
    @pytest.mark.asyncio
    async def test_slot_enforces_inter_start_gap(self):
        """Two sequential slots must be spaced by at least min_gap_seconds."""
        t = _make(min_gap_seconds=0.05)

        started = time.monotonic()
        async with t.slot("http://example.com/a"):
            pass
        async with t.slot("http://example.com/b"):
            pass
        elapsed = time.monotonic() - started

        # First slot starts immediately (nothing recorded yet); the second must
        # wait out the gap. So total >= one gap interval — and, since a cold
        # throttle paces nobody, comfortably under two.
        assert elapsed >= 0.05
        assert elapsed < 0.10

    @pytest.mark.asyncio
    async def test_gap_is_measured_between_starts_not_durations(self):
        """A body longer than the gap leaves nothing to wait out.

        The documented unit is the interval between request *starts*: a slow
        request has already paid the gap by the time it releases. Measuring from
        release instead would silently halve every provider's throughput.
        """
        t = _make(min_gap_seconds=0.10)

        async with t.slot("http://example.com/a"):
            await asyncio.sleep(0.20)

        released = time.monotonic()
        async with t.slot("http://example.com/b"):
            waited = time.monotonic() - released

        assert waited < 0.05

    @pytest.mark.asyncio
    async def test_slot_caps_peak_concurrency(self):
        """No more than max_concurrent bodies run inside slot() at once."""
        t = _make(max_concurrent=4, max_pending=100)
        in_flight = 0
        peak = 0

        async def worker():
            nonlocal in_flight, peak
            async with t.slot("http://example.com"):
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.01)
                in_flight -= 1

        await asyncio.gather(*[worker() for _ in range(12)])
        assert peak <= 4

    @pytest.mark.asyncio
    async def test_per_host_mode_still_caps_global_concurrency(self):
        """max_concurrent bounds *our* egress, so it stays global under per_host.

        Making the semaphore per-host would let a 12-publisher walk open 12
        parallel streams, however polite that is to each publisher individually.
        """
        t = _make(max_concurrent=4, max_pending=100, per_host=True)
        in_flight = 0
        peak = 0

        async def worker(i: int):
            nonlocal in_flight, peak
            async with t.slot(f"http://h{i}.example/x"):
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.01)
                in_flight -= 1

        await asyncio.gather(*[worker(i) for i in range(12)])
        assert peak <= 4

    @pytest.mark.asyncio
    async def test_slot_is_held_for_whole_body(self):
        """pending reflects an open slot for the full async-with lifetime.

        This is what lets a streaming PDF download hold the slot while bytes
        flush — the slot is not released the moment the GET is fired.
        """
        t = _make()
        assert t.pending == 0
        async with t.slot("http://example.com"):
            assert t.pending == 1
        assert t.pending == 0

    @pytest.mark.asyncio
    async def test_pending_is_released_when_the_body_raises(self):
        """A failing request must not leak a permanent slot.

        Without the finally, each error burns one of max_pending until restart — a
        provider that 500s a few times would answer backpressure forever after.
        """
        t = _make()

        with pytest.raises(RuntimeError):
            async with t.slot("http://example.com"):
                raise RuntimeError("upstream blew up")

        assert t.pending == 0

    @pytest.mark.asyncio
    async def test_semaphore_is_released_when_the_body_raises(self):
        """The concurrency permit comes back too, not just the pending count."""
        t = _make(max_concurrent=1)

        with pytest.raises(RuntimeError):
            async with t.slot("http://example.com"):
                raise RuntimeError("upstream blew up")

        async def take_slot():
            async with t.slot("http://example.com"):
                return True

        # A leaked permit deadlocks here rather than failing an assertion.
        assert await asyncio.wait_for(take_slot(), timeout=1.0)


class TestBurstCapAndStats:
    @pytest.mark.asyncio
    async def test_admits_max_pending_callers_and_refuses_the_next(self):
        """The burst-cap boundary, under real concurrency rather than a set pending.

        ``pending`` counts in-flight *plus* queued callers, so max_pending is total
        admitted callers: at max_concurrent=1, max_pending=2, exactly one caller
        waits behind the in-flight one before the third is refused.
        """
        t = _make(max_concurrent=1, max_pending=2)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            async with t.slot("http://example.com"):
                entered.set()
                await release.wait()

        in_flight = asyncio.create_task(hold())
        await entered.wait()
        # Admitted at exactly the cap: queues on the semaphore, does not raise.
        queued = asyncio.create_task(hold())
        await _until(lambda: t.pending == 2)

        with pytest.raises(http.LocalBackpressureError):
            async with t.slot("http://example.com"):
                pass

        release.set()
        await asyncio.wait_for(asyncio.gather(in_flight, queued), timeout=1.0)
        assert t.pending == 0
        assert not queued.cancelled()

    @pytest.mark.asyncio
    async def test_burst_cap_raises_and_counts(self):
        """The (max_pending+1)-th queued caller fails fast with backpressure."""
        t = _make(max_pending=5)
        t.pending = 5  # simulate 5 already queued

        with pytest.raises(http.LocalBackpressureError) as excinfo:
            async with t.slot("http://example.com"):
                pass

        assert excinfo.value.pending == 5
        assert excinfo.value.max_pending == 5
        assert excinfo.value.provider == "TestProvider"
        # The refusal is not itself a request, and must not leave a phantom caller.
        assert t.pending == 5
        snap = stats.snapshot()["providers"]
        assert snap.get("testprovider", {}).get("http_calls", 0) == 0
        assert snap.get("testprovider", {}).get("backpressure_refusals") == 1

    @pytest.mark.asyncio
    async def test_slot_counts_http_calls(self):
        """A successful slot increments the http_calls counter once."""
        t = _make()
        async with t.slot("http://example.com"):
            pass
        snap = stats.snapshot()["providers"]
        assert snap.get("testprovider", {}).get("http_calls") == 1

    @pytest.mark.asyncio
    async def test_slot_can_suppress_the_http_call_count(self):
        """count_request=False is how get() avoids double-counting its attempts.

        get_with_retry counts each attempt it actually makes; counting the slot too
        would over-report outbound volume by one per call.
        """
        t = _make()
        async with t.slot("http://example.com", count_request=False):
            pass
        snap = stats.snapshot()["providers"]
        assert snap.get("testprovider", {}).get("http_calls", 0) == 0

    @pytest.mark.asyncio
    async def test_reset_zeroes_state_and_rebuilds_primitives(self):
        """reset() clears counters and rebuilds the loop-bound lock/semaphore."""
        t = _make(max_concurrent=2)
        t.pending = 3
        t._last_start["x"] = 123.0
        old_sem, old_lock = t._sem, t._lock

        t.reset()

        assert t.pending == 0
        assert t._last_start == {}
        assert t._sem is not old_sem
        assert t._lock is not old_lock

        # Rebuilt at the configured capacity, asserted through the behaviour rather
        # than asyncio's private counter: two callers run at once, a third waits.
        held = asyncio.Event()
        release = asyncio.Event()
        running = 0

        async def worker():
            nonlocal running
            async with t.slot("http://example.com"):
                running += 1
                if running == 2:
                    held.set()
                await release.wait()

        tasks = [asyncio.create_task(worker()) for _ in range(3)]
        await asyncio.wait_for(held.wait(), timeout=1.0)
        await asyncio.sleep(0)
        assert running == 2
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=1.0)


class TestThrottleGet:
    @pytest.mark.asyncio
    async def test_get_fires_request_inside_slot(self):
        """get() runs http.get_with_retry inside the slot and returns the response."""
        t = _make()
        resp = MagicMock()
        resp.status_code = 200
        client = MagicMock()
        client.get = AsyncMock(return_value=resp)

        out = await t.get(client, "http://example.com", params={"x": "1"})

        assert out is resp
        client.get.assert_awaited_once()
        snap = stats.snapshot()["providers"]
        assert snap.get("testprovider", {}).get("http_calls") == 1

    @pytest.mark.asyncio
    async def test_get_threads_retry_attempts_into_get_with_retry(self, monkeypatch):
        """A provider's retry_attempts policy reaches get_with_retry as max_attempts."""
        t = _make(retry_attempts=3)
        captured: dict = {}

        async def fake_get_with_retry(client, url, **kwargs):
            captured.update(kwargs)
            return MagicMock(status_code=200)

        monkeypatch.setattr(http, "get_with_retry", fake_get_with_retry)

        await t.get(MagicMock(), "http://example.com")

        assert captured["max_attempts"] == 3

    def test_retry_attempts_defaults_to_two(self):
        """The default is one transparent retry (1 original + 1)."""
        assert _make().retry_attempts == 2


class TestPolicyIsClamped:
    """A typo'd policy constant must degrade, not hang.

    Mirrors ``get_with_retry``'s clamp of ``max_attempts``: nothing validates a
    provider module's constants, and the failure modes are silent — Semaphore(0)
    waits forever with no timeout, and max_pending=0 refuses every caller.
    """

    def test_max_concurrent_floors_at_one(self):
        assert _make(max_concurrent=0).max_concurrent == 1

    def test_max_pending_floors_at_one(self):
        assert _make(max_pending=0).max_pending == 1

    def test_retry_attempts_floors_at_one(self):
        assert _make(retry_attempts=0).retry_attempts == 1

    def test_gap_floors_at_zero(self):
        assert _make(min_gap_seconds=-5.0).min_gap_seconds == 0.0

    @pytest.mark.asyncio
    async def test_a_zero_concurrency_throttle_still_serves(self):
        t = _make(max_concurrent=0)

        async def take_slot():
            async with t.slot("http://example.com"):
                return True

        assert await asyncio.wait_for(take_slot(), timeout=1.0)


# ---------------------------------------------------------------------------
# Per-host pacing (opt-in)
# ---------------------------------------------------------------------------
#
# For a client whose URLs are not one API. `openaccess` resolves DOIs to
# arbitrary publisher CDNs, and a reference walk through one journal lands many
# of them on the same domain — which a single global timestamp either paces far
# too loosely (gap 0) or paces every unrelated host for (one global gap).
# Verified here once rather than per provider.


class TestPerHostPacing:
    @pytest.mark.asyncio
    async def test_per_host_gap_delays_a_repeat_host(self):
        t = _make(min_gap_seconds=0.05, per_host=True)
        start = time.monotonic()
        async with t.slot("http://a.example/one"):
            pass
        async with t.slot("http://a.example/two"):
            pass
        # Keyed on netloc, not the whole URL: two paths on one host share pacing.
        assert time.monotonic() - start >= 0.05

    @pytest.mark.asyncio
    async def test_per_host_gap_does_not_delay_a_different_host(self):
        t = _make(min_gap_seconds=0.20, per_host=True)
        start = time.monotonic()
        async with t.slot("http://a.example/one"):
            pass
        async with t.slot("http://b.example/one"):
            pass
        assert time.monotonic() - start < 0.20

    @pytest.mark.asyncio
    async def test_global_mode_still_delays_across_hosts(self):
        # Pins that the seven API providers did NOT change: with per_host off, two
        # distinct hosts still pace against one timestamp.
        t = _make(min_gap_seconds=0.05)
        start = time.monotonic()
        async with t.slot("http://a.example/one"):
            pass
        async with t.slot("http://b.example/one"):
            pass
        assert time.monotonic() - start >= 0.05

    @pytest.mark.asyncio
    async def test_global_mode_keeps_one_key(self):
        # The map is the single home for both modes; global mode is the dict of
        # size one it degenerates to, which is why the prune never fires there.
        t = _make(min_gap_seconds=0.0)
        async with t.slot("http://a.example/one"):
            pass
        async with t.slot("http://b.example/one"):
            pass
        assert len(t._last_start) == 1

    @pytest.mark.asyncio
    async def test_concurrent_distinct_hosts_do_not_serialise(self):
        """The acceptance criterion for the reservation design.

        ``slot`` reserves its start instant under the lock and sleeps outside it.
        Holding the lock across the sleep instead would make host A's wait block
        host B's lock acquisition, collapsing the effective rate back to
        1/min_gap globally — at which point ``per_host`` buys nothing over just
        setting a global gap. This test fails under that arrangement.
        """
        t = _make(max_concurrent=4, min_gap_seconds=0.30, per_host=True)

        # Prime only the slow host, so it owes a full gap while the other is
        # brand new and owes nothing.
        async with t.slot("http://slow.example/x"):
            pass

        latencies: dict[str, float] = {}

        async def touch(host: str) -> None:
            began = time.monotonic()
            async with t.slot(f"http://{host}.example/x"):
                latencies[host] = time.monotonic() - began

        await asyncio.gather(touch("slow"), touch("fresh"))

        # The unrelated host must not queue behind the sleeper. Under
        # sleep-inside-lock it cannot even compute its own wait until the slow
        # host's 0.3s sleep releases the shared lock.
        assert latencies["slow"] >= 0.25
        assert latencies["fresh"] < 0.10, (
            f"an unrelated host waited {latencies['fresh']:.2f}s behind a paced one"
        )

    @pytest.mark.asyncio
    async def test_netloc_key_is_case_insensitive(self):
        # RFC 3986 makes netloc case-insensitive, and OpenAlex-supplied URLs are
        # inconsistently cased — treating them as two hosts would halve the gap.
        t = _make(min_gap_seconds=0.05, per_host=True)
        start = time.monotonic()
        async with t.slot("http://A.Example/one"):
            pass
        async with t.slot("http://a.example/two"):
            pass
        assert time.monotonic() - start >= 0.05

    @pytest.mark.asyncio
    async def test_port_is_part_of_the_host_key(self):
        # One host on two ports is two services.
        t = _make(min_gap_seconds=0.20, per_host=True)
        start = time.monotonic()
        async with t.slot("http://a.example:8080/one"):
            pass
        async with t.slot("http://a.example:9090/one"):
            pass
        assert time.monotonic() - start < 0.20

    @pytest.mark.asyncio
    async def test_reset_clears_per_host_state(self):
        t = _make(min_gap_seconds=0.01, per_host=True)
        async with t.slot("http://a.example/one"):
            pass
        assert t._last_start

        t.reset()

        assert t._last_start == {}

    @pytest.mark.asyncio
    async def test_host_map_is_bounded_by_the_age_sweep(self):
        # gap 0 means every recorded start is instantly older than the window, so
        # the sweep can drop all of them — the cheap, exact case.
        t = _make(min_gap_seconds=0.0, per_host=True)
        for i in range(_MAX_TRACKED_HOSTS + 50):
            async with t.slot(f"http://h{i}.example/x"):
                pass

        assert len(t._last_start) <= _MAX_TRACKED_HOSTS

    @pytest.mark.asyncio
    async def test_host_map_is_bounded_even_when_every_entry_is_fresh(self):
        # A gap wide enough that nothing has expired: the sweep drops nothing, so
        # the oldest-first fallback is what has to hold the cap. Those entries are
        # nearest expiry anyway, so at worst one request starts early.
        t = _make(min_gap_seconds=3600.0, per_host=True)
        # Populate directly: taking real slots would sleep for an hour apiece.
        now = time.monotonic()
        for i in range(_MAX_TRACKED_HOSTS + 50):
            t._last_start[f"h{i}.example"] = now + i
        t._prune(now)

        assert len(t._last_start) <= _MAX_TRACKED_HOSTS
        # The newest survive; the oldest are the ones dropped.
        assert "h0.example" not in t._last_start
        assert f"h{_MAX_TRACKED_HOSTS + 49}.example" in t._last_start

    @pytest.mark.asyncio
    async def test_host_map_exactly_at_the_cap_is_left_alone(self):
        """The cap is inclusive: at _MAX_TRACKED_HOSTS the sweep does not run.

        Every entry here is long expired, so a sweep would drop all of them — which
        is what makes the early return observable rather than a no-op.
        """
        t = _make(min_gap_seconds=0.0, per_host=True)
        now = time.monotonic()
        for i in range(_MAX_TRACKED_HOSTS):
            t._last_start[f"h{i}.example"] = now - 60.0

        t._prune(now)

        assert len(t._last_start) == _MAX_TRACKED_HOSTS

    @pytest.mark.asyncio
    async def test_age_sweep_keeps_an_entry_that_can_still_produce_a_wait(self):
        """The sweep prunes against the real clock, not the reserved start.

        A caller that owes a wait reserves ``now + wait``; sweeping against that
        instant drops every entry in ``(now - gap, now + wait - gap]``, each of
        which would still have paced a caller arriving now. Only the real clock
        makes the sweep semantics-preserving, as its docstring claims.
        """
        t = _make(min_gap_seconds=0.05, per_host=True)
        now = time.monotonic()
        t._last_start["self.example"] = now  # forces the caller below to wait
        t._last_start["live.example"] = now - 0.03  # still paces until now + 0.02
        for i in range(_MAX_TRACKED_HOSTS):
            t._last_start[f"expired{i}.example"] = now - 60.0

        async with t.slot("http://self.example/x"):
            pass

        assert "live.example" in t._last_start


class TestQuotaGate:
    """The refusal that costs no request: a spent budget fails before the caps."""

    @staticmethod
    def _throttle(**overrides) -> Throttle:
        return Throttle(
            **{
                "namespace": "openalex",
                "label": "OpenAlex",
                "max_concurrent": 4,
                "min_gap_seconds": 0,
                **overrides,
            }
        )

    @pytest.mark.asyncio
    async def test_a_spent_budget_refuses_before_any_request(self):
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)

        with pytest.raises(http.QuotaExhaustedError) as excinfo:
            async with self._throttle().slot("https://api.openalex.org/works"):
                pytest.fail("the slot must not admit a caller with no budget")

        assert excinfo.value.provider == "OpenAlex"
        assert excinfo.value.limit == 1000

    @pytest.mark.asyncio
    async def test_an_unmetered_caller_passes_a_spent_budget(self):
        """A spent budget is a claim about credits, and a free class spends none.

        Regression: the lockout was namespace-wide, so one 429 earned by a paid call
        refused openalex's zero-credit classes until the window refilled.
        """
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)
        admitted = False

        async with self._throttle().slot("https://api.openalex.org/works/W1", metered=False):
            admitted = True

        assert admitted

    @pytest.mark.asyncio
    async def test_an_unmetered_caller_still_answers_the_burst_cap(self):
        """Only the quota gate is skipped; the local caps are not a budget claim."""
        throttle = self._throttle()
        throttle.pending = throttle.max_pending

        with pytest.raises(http.LocalBackpressureError):
            throttle.admit(metered=False)

    @pytest.mark.asyncio
    async def test_a_metered_caller_is_still_refused_alongside_a_free_one(self):
        """The two classes part company at the gate, in the same window."""
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)
        throttle = self._throttle()

        throttle.admit(metered=False)

        with pytest.raises(http.QuotaExhaustedError):
            throttle.admit()

    @pytest.mark.asyncio
    async def test_remaining_budget_admits_the_caller(self):
        stats.record_quota("openalex", limit=1000, remaining=1, reset_seconds=100.0)

        async with self._throttle().slot("https://api.openalex.org/works"):
            pass

    @pytest.mark.asyncio
    async def test_a_provider_that_advertises_nothing_is_unaffected(self):
        async with Throttle(
            namespace="arxiv", label="arXiv", max_concurrent=1, min_gap_seconds=0
        ).slot("https://export.arxiv.org/api/query"):
            pass

    @pytest.mark.asyncio
    async def test_the_refusal_is_counted_and_costs_no_http_call(self):
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)

        with pytest.raises(http.QuotaExhaustedError):
            async with self._throttle().slot("https://api.openalex.org/works"):
                pass

        row = stats.snapshot()["providers"]["openalex"]
        assert row["quota_refusals"] == 1
        assert "http_calls" not in row

    @pytest.mark.asyncio
    async def test_the_refusal_does_not_leak_a_pending_slot(self):
        """Raised before `pending += 1`, so it cannot also exhaust the burst cap."""
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)
        throttle = self._throttle()

        for _ in range(10):
            with pytest.raises(http.QuotaExhaustedError):
                async with throttle.slot("https://api.openalex.org/works"):
                    pass

        assert throttle.pending == 0

    @pytest.mark.asyncio
    async def test_quota_outranks_the_burst_cap(self):
        """Both would refuse; the quota verdict is the one an agent can act on."""
        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)
        throttle = self._throttle()
        throttle.pending = throttle.max_pending

        with pytest.raises(http.QuotaExhaustedError):
            async with throttle.slot("https://api.openalex.org/works"):
                pass

    @pytest.mark.asyncio
    async def test_a_budget_spent_while_queued_refuses_the_waiting_caller(self):
        """The quota is re-checked once a permit is won, not only on arrival.

        A caller can sit on the semaphore for as long as the holder's retries take,
        and sending it upstream on a budget a sibling already spent is the request
        the lockout exists to prevent.
        """
        throttle = self._throttle(max_concurrent=1, max_pending=3)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold():
            async with throttle.slot("https://api.openalex.org/works"):
                entered.set()
                await release.wait()

        async def queued():
            async with throttle.slot("https://api.openalex.org/works"):
                pytest.fail("ran on a spent budget")

        in_flight = asyncio.create_task(hold())
        await entered.wait()
        waiting = asyncio.create_task(queued())
        await _until(lambda: throttle.pending == 2)

        stats.record_quota("openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True)
        release.set()

        with pytest.raises(http.QuotaExhaustedError):
            await waiting
        await in_flight
        assert throttle.pending == 0

    @pytest.mark.asyncio
    async def test_a_caller_already_inside_the_slot_is_not_interrupted(self):
        """The re-check sits before the yield, so an in-flight request completes."""
        throttle = self._throttle()
        ran = False

        async with throttle.slot("https://api.openalex.org/works"):
            stats.record_quota(
                "openalex", limit=1000, remaining=0, reset_seconds=100.0, refused=True
            )
            ran = True

        assert ran

    @pytest.mark.asyncio
    async def test_a_caller_at_the_burst_cap_is_admitted_once_it_holds_a_permit(self):
        """The re-check is the quota half only, and this is the shape that proves it.

        `pending` already counts the caller, so re-running the burst cap after the
        semaphore refuses at exactly the occupancy the entry gate just admitted.
        It bites when a permit is free at entry — `max_concurrent >= max_pending` —
        because then nothing has exited to decrement `pending` first.
        """
        throttle = self._throttle(max_concurrent=2, max_pending=2)
        release = asyncio.Event()
        admitted = 0

        async def worker():
            nonlocal admitted
            async with throttle.slot("https://api.openalex.org/works"):
                admitted += 1
                await release.wait()

        first = asyncio.create_task(worker())
        await _until(lambda: admitted == 1)
        second = asyncio.create_task(worker())
        await _until(lambda: admitted == 2)

        assert throttle.pending == throttle.max_pending
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)
        assert throttle.pending == 0


class TestSubGap:
    """The stricter per-class gap in front of a throttle: paced, and refused like it."""

    @pytest.mark.asyncio
    async def test_the_first_wait_is_free_and_the_second_waits_out_the_gap(self):
        gap = SubGap(_make(), min_gap_seconds=0.05)

        started = time.monotonic()
        await gap.wait()
        assert time.monotonic() - started < 0.05
        await gap.wait()

        assert time.monotonic() - started >= 0.05

    @pytest.mark.asyncio
    async def test_queued_callers_count_against_the_throttles_max_pending(self):
        gap = SubGap(_make(max_pending=2), min_gap_seconds=10.0)
        await gap.wait()  # stamps a start, so the next callers queue on the gap
        first = asyncio.create_task(gap.wait())
        second = asyncio.create_task(gap.wait())
        await _until(lambda: gap.pending == 2)

        with pytest.raises(http.LocalBackpressureError) as excinfo:
            await gap.wait()

        assert excinfo.value.max_pending == 2
        assert excinfo.value.min_gap_seconds == 10.0
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        assert gap.pending == 0

    @pytest.mark.asyncio
    async def test_a_spent_quota_refuses_without_sleeping_or_stamping(self, monkeypatch):
        gap = SubGap(_make(), min_gap_seconds=10.0)
        stats.record_quota(
            "testprovider", limit=None, remaining=0, reset_seconds=100.0, refused=True
        )
        sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)

        with pytest.raises(http.QuotaExhaustedError):
            await gap.wait()

        sleep.assert_not_awaited()
        assert gap._last_start is None
        assert gap.pending == 0

    @pytest.mark.asyncio
    async def test_a_quota_spent_while_queued_refuses_without_stamping(self):
        gap = SubGap(_make(), min_gap_seconds=0.05)
        await gap.wait()
        stamped = gap._last_start
        async with gap._lock:  # hold the gap so the next caller queues
            waiter = asyncio.create_task(gap.wait())
            await _until(lambda: gap.pending == 1)
            stats.record_quota(
                "testprovider", limit=None, remaining=0, reset_seconds=100.0, refused=True
            )

        with pytest.raises(http.QuotaExhaustedError):
            await waiter
        assert gap._last_start == stamped

    @pytest.mark.asyncio
    async def test_reset_clears_the_start_and_rebuilds_the_lock(self):
        gap = SubGap(_make(), min_gap_seconds=0.05)
        await gap.wait()
        stale_lock = gap._lock

        gap.reset()

        assert gap._last_start is None
        assert gap._lock is not stale_lock


class TestWiden:
    """A provider that learns upstream granted it a faster tier can take it, but
    only in that direction: the semaphore is built once and can gain permits,
    never shed them, so a policy taken on a guess would be unrecoverable.
    """

    def test_raises_the_concurrency_cap(self):
        t = _make(max_concurrent=1)
        t.widen(max_concurrent=3, min_gap_seconds=0.0)
        assert t.max_concurrent == 3

    def test_adds_the_matching_permits(self):
        t = _make(max_concurrent=1)
        t.widen(max_concurrent=3, min_gap_seconds=0.0)
        assert t._sem._value == 3

    def test_lowers_the_gap(self):
        t = _make(min_gap_seconds=0.2)
        t.widen(max_concurrent=1, min_gap_seconds=0.1)
        assert t.min_gap_seconds == pytest.approx(0.1)

    def test_a_narrower_policy_is_a_no_op(self):
        t = _make(max_concurrent=3, min_gap_seconds=0.1)
        t.widen(max_concurrent=1, min_gap_seconds=0.2)
        assert t.max_concurrent == 3
        assert t.min_gap_seconds == pytest.approx(0.1)

    def test_repeating_it_does_not_keep_adding_permits(self):
        t = _make(max_concurrent=1)
        for _ in range(4):
            t.widen(max_concurrent=3, min_gap_seconds=0.0)
        assert t.max_concurrent == 3
        assert t._sem._value == 3

    def test_the_concurrency_floor_still_holds(self):
        t = _make(max_concurrent=1)
        t.widen(max_concurrent=0, min_gap_seconds=0.0)
        assert t.max_concurrent == 1

    def test_the_gap_floor_still_holds(self):
        t = _make(min_gap_seconds=0.2)
        t.widen(max_concurrent=1, min_gap_seconds=-5.0)
        assert t.min_gap_seconds == 0.0

    @pytest.mark.asyncio
    async def test_the_added_permits_are_usable(self):
        t = _make(max_concurrent=1, min_gap_seconds=0.0)
        t.widen(max_concurrent=3, min_gap_seconds=0.0)
        held = asyncio.Event()

        async def hold():
            async with t.slot("http://example.com"):
                held.set()
                await asyncio.sleep(0.05)

        first = asyncio.create_task(hold())
        await held.wait()
        async with t.slot("http://example.com"):
            pass  # would deadlock against a single permit
        await first


class TestSubGapWiden:
    """The sub-gap's half of a confirmed promotion: a provider moves both gates the
    same way, so search pacing cannot stay at the public rate while singles speed up.
    """

    def test_lowers_the_gap(self):
        gap = SubGap(_make(), min_gap_seconds=1.0)
        gap.widen(min_gap_seconds=0.334)
        assert gap.min_gap_seconds == pytest.approx(0.334)

    def test_a_narrower_gap_is_a_no_op(self):
        gap = SubGap(_make(), min_gap_seconds=0.334)
        gap.widen(min_gap_seconds=1.0)
        assert gap.min_gap_seconds == pytest.approx(0.334)

    def test_the_floor_still_holds(self):
        gap = SubGap(_make(), min_gap_seconds=1.0)
        gap.widen(min_gap_seconds=-5.0)
        assert gap.min_gap_seconds == 0.0

    def test_repeating_it_changes_nothing(self):
        gap = SubGap(_make(), min_gap_seconds=1.0)
        for _ in range(4):
            gap.widen(min_gap_seconds=0.334)
        assert gap.min_gap_seconds == pytest.approx(0.334)

    @pytest.mark.asyncio
    async def test_the_next_caller_waits_the_widened_gap(self):
        gap = SubGap(_make(), min_gap_seconds=10.0)
        await gap.wait()  # stamps a start the next caller would queue 10s behind
        gap.widen(min_gap_seconds=0.0)

        started = time.monotonic()
        await gap.wait()

        assert time.monotonic() - started < 1.0


class TestSubGapGet:
    @pytest.mark.asyncio
    async def test_waits_then_delegates_to_parent_throttle(self, monkeypatch):
        parent = _make(min_gap_seconds=0.0)
        gap = SubGap(parent, min_gap_seconds=0.0)
        order: list[str] = []

        orig_wait = gap.wait

        async def _wait():
            order.append("wait")
            await orig_wait()

        async def _get(client, url, *, metered=True, **kwargs):
            order.append(f"get:{url}:metered={metered}:params={kwargs.get('params')}")
            return "ok"

        monkeypatch.setattr(gap, "wait", _wait)
        monkeypatch.setattr(parent, "get", _get)

        out = await gap.get(
            client=None, url="https://example.org/q", metered=False, params={"q": "x"}
        )
        assert out == "ok"
        assert order == ["wait", "get:https://example.org/q:metered=False:params={'q': 'x'}"]
