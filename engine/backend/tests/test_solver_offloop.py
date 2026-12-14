"""The solver runs off the event loop, one solve at a time, so API requests keep
being served while a wave solves."""
from __future__ import annotations

import asyncio
import threading
import time

from tests.test_venues import BANER_PUNE, _two_squads_in_pool


async def test_a_slow_solve_does_not_freeze_the_event_loop(client, db, monkeypatch):
    from app.matches import solver_bridge
    from app.worker import run_region_wave

    real = solver_bridge.find_match
    seen = {}

    def slow_find_match(squads, rooms, *args, **kwargs):
        seen["thread"] = threading.current_thread().name
        time.sleep(0.4)  # stands in for a big solve that holds its thread
        return real(squads, rooms, *args, **kwargs)

    monkeypatch.setattr(solver_bridge, "find_match", slow_find_match)
    _, region = await _two_squads_in_pool(client, db, BANER_PUNE, BANER_PUNE)

    gaps, done = [], asyncio.Event()

    async def heartbeat():
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await run_region_wave(db, region)
    done.set()
    await beat

    assert seen["thread"].startswith("matchpoint-solver")
    assert max(gaps) < 0.2, f"event loop stalled for {max(gaps):.2f}s during the solve"
    assert await db.matches.count_documents({}) == 1


async def test_solves_run_one_at_a_time(monkeypatch):
    from app import worker

    active, peak = 0, 0
    lock = threading.Lock()

    def tracked(*_args):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return []

    monkeypatch.setattr(worker.solver_bridge, "find_match", tracked)

    await asyncio.gather(*(worker._solve([], []) for _ in range(4)))

    assert peak == 1
