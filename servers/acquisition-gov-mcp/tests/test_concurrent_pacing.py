"""Concurrent pacing: slow Acquisition.gov calls overlap, call starts stay spaced."""
from __future__ import annotations

import asyncio
import json

import pytest

from acquisition_gov_mcp import server
from acquisition_gov_mcp._throughput import AcquisitionGovPacer


def _fake_time():
    now = [1_800_000_000.0]

    async def sleep(seconds):
        now[0] += seconds
        await asyncio.sleep(0)

    return now, (lambda: now[0]), sleep


def _pacer(tmp_path, clock, sleep):
    return AcquisitionGovPacer(
        pacing_dir=tmp_path, environment={}, clock=clock, sleep=sleep,
    )


def test_server_uses_concurrent_pacer():
    pacer = server._pacer
    assert isinstance(pacer, AcquisitionGovPacer)
    assert pacer.MAX_IN_FLIGHT == 3
    assert pacer.default_interval == 3.0


def test_slow_calls_overlap_and_starts_stay_spaced(tmp_path):
    now, clock, sleep = _fake_time()
    pacer = _pacer(tmp_path, clock, sleep)
    release = asyncio.Event()
    events = []

    async def call(name):
        async with pacer.request_slot():
            events.append(("start", name, now[0]))
            await release.wait()  # a slow government call
            events.append(("end", name, now[0]))

    async def scenario():
        tasks = [asyncio.create_task(call(i)) for i in range(3 + 1)]
        for _ in range(200):
            if sum(e[0] == "start" for e in events) == 3:
                break
            await asyncio.sleep(0.01)
        started = [e for e in events if e[0] == "start"]
        # Every slot is in use while the first call is still running.
        assert len(started) == 3
        assert not any(e[0] == "end" for e in events)
        # The extra caller waits in line for a free slot instead of failing.
        await asyncio.sleep(0.1)
        assert sum(e[0] == "start" for e in events) == 3
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())
    starts = [e[2] for e in events if e[0] == "start"]
    assert len(starts) == 3 + 1
    first_end = next(i for i, e in enumerate(events) if e[0] == "end")
    second_start = [i for i, e in enumerate(events) if e[0] == "start"][1]
    assert second_start < first_end, "second call must start before the first finishes"
    assert all(b - a >= 3.0 - 1e-6 for a, b in zip(starts, starts[1:]))


def test_provider_cooldown_is_shared_and_respected(tmp_path):
    now, clock, sleep = _fake_time()
    pacer = _pacer(tmp_path, clock, sleep)

    async def scenario():
        async with pacer.request_slot() as slot:
            target = now[0] + 20  # as if the provider sent Retry-After: 20
            slot.cooldown_until = target
        async with pacer.request_slot():
            assert now[0] >= target

    asyncio.run(scenario())
    state = json.loads(next(tmp_path.glob("*.json")).read_text())
    assert state["cooldown_until"] > 0


def test_override_can_slow_but_not_speed_up(tmp_path):
    now, clock, sleep = _fake_time()
    fast = AcquisitionGovPacer(pacing_dir=tmp_path,
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.01"}, clock=clock, sleep=sleep)
    starts = []

    async def scenario():
        for _ in range(3):
            async with fast.request_slot():
                starts.append(now[0])

    asyncio.run(scenario())
    assert all(b - a >= 3.0 - 1e-6 for a, b in zip(starts, starts[1:]))


def test_unreadable_state_fails_closed(tmp_path):
    now, clock, sleep = _fake_time()
    pacer = _pacer(tmp_path, clock, sleep)
    (tmp_path / f"{pacer._identity()}.json").write_text("{not json")

    async def scenario():
        async with pacer.request_slot():
            pass

    with pytest.raises(RuntimeError, match="pacing state is unreadable"):
        asyncio.run(scenario())


def test_long_cooldown_still_refused_by_bounded_sleep(tmp_path):
    import time

    pacer = AcquisitionGovPacer(pacing_dir=tmp_path, environment={}, sleep=server._bounded_pacing_sleep)
    (tmp_path / f"{pacer._identity()}.json").write_text(
        json.dumps({"last_started": 0, "cooldown_until": time.time() + 1800})
    )

    async def scenario():
        async with pacer.request_slot():
            raise AssertionError("no government call may start during a long cooldown")

    with pytest.raises(server.GovernmentApiError, match="limiting requests right now"):
        asyncio.run(scenario())
