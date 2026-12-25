"""LOAD-01 through LOAD-08. Virtual arrivals, stalled transport and loopback."""

import asyncio
import json
from collections import Counter

import httpx
import pytest
from pydantic import ValidationError

from infra.workload.client import execute
from infra.workload.engine import Attempt, produce, report, run
from infra.workload.plan import Config, offsets, plan


def test_virtual_clock_no_drift():
    cfg = Config(duration=1, rate=4)
    items = [Attempt(a) for a in plan(cfg)]
    now = 0.0
    ticks = []

    async def sleep(delay):
        nonlocal now
        now += delay + 0.01
        ticks.append(now)

    queue = asyncio.Queue()
    asyncio.run(produce(items, queue, cfg, lambda: now, sleep))
    assert queue.qsize() == 4
    assert offsets(cfg) == [0, 0.25, 0.5, 0.75]
    assert ticks == pytest.approx([0.26, 0.51, 0.76])


def test_poisson_seed_and_independent_choices():
    cfg = Config(profile="poisson", duration=100, rate=10)
    times = offsets(cfg)
    assert 850 < len(times) < 1150
    assert times == offsets(Config(profile="poisson", duration=100, rate=10, repeat=1))
    assert times != offsets(Config(profile="poisson", duration=100, rate=10, seed=18))
    assert plan(cfg) == plan(cfg)
    assert times == sorted(set(times))


def test_burst_and_ramp():
    cfg = Config(profile="burst", duration=2, burst_size=4, window_ms=200)
    assert offsets(cfg) == pytest.approx([0, 0.05, 0.1, 0.15, 1, 1.05, 1.1, 1.15])
    ramp = Config(profile="ramp-up", duration=3, rate=2, end_rate=8)
    assert Counter(map(int, offsets(ramp))) == {0: 3, 1: 5, 2: 7}
    assert len(offsets(Config(limit=3))) == 3


def test_mix_and_replay_identity():
    items = plan(Config(rate=100, duration=1, invalid=0.25, repeat=0.2))
    assert len({a.user for a in items}) == 8
    originals = [a for a in items if a.source is None]
    assert len(originals) == 80
    assert sum(a.invalid for a in originals) == 20
    for i, a in enumerate(items):
        if a.source is not None:
            assert a.source < i
            source = items[a.source]
            assert source.source is None
            assert (source.user, source.invalid) == (a.user, a.invalid)


def test_stalled_worker_and_deadline():
    async def stalled(event, source):
        await asyncio.Event().wait()
        return 1

    cfg = Config(
        duration=0.5, limit=20, rate=200, workers=1, queue=1, repeat=0, drain=0.05
    )
    result = asyncio.run(run(cfg, stalled))
    assert result["planned"] == 20
    assert result["unsent"] == 19
    assert result["outcomes"] == {"queue_full": 18, "cancelled": 1, "deadline": 1}
    assert result["errors"] == 1
    assert result["elapsed_s"] < 1


def test_late_is_independent_of_delivery():
    cfg = Config(limit=2, rate=1)
    first, second = plan(cfg)
    result = report(
        cfg,
        [Attempt(first, "created", 1.01, 1), Attempt(second, "created", 1.001, 2)],
        1.1,
    )
    assert result["late"] == 1
    assert result["created"] == 2
    assert result["lag_ms"]["p95"] == 1010
    assert result["per_second"][:2] == [
        {"second": 0, "planned": 1, "sent": 0},
        {"second": 1, "planned": 1, "sent": 2},
    ]


def test_transport_failure_and_missing_original():
    async def fail(event, source):
        raise httpx.ReadTimeout("private diagnostic")

    result = asyncio.run(run(Config(limit=2, repeat=1, rate=50), fail))
    assert result["outcomes"] == {"transport": 1, "source_unavailable": 1}
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize(
    "value",
    [
        {"url": "https://example.org"},
        {"duration": float("inf")},
        {"workers": 0},
        {"queue": 0},
        {"limit": 2049},
        {"profile": "ramp-up", "rate": 70},
        {"repeat": -1},
        {"seed": True},
    ],
)
def test_config_before_io(value):
    with pytest.raises(ValidationError):
        Config.model_validate(value)


def test_clean_loopback_per_run(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    cfg = Config(
        rate=5, duration=1, limit=4, users=2, repeat=0.5, invalid=0.5, workers=1
    )
    first, second = asyncio.run(execute(cfg)), asyncio.run(execute(cfg))
    assert first["run_id"] != second["run_id"]
    for result in (first, second):
        assert result["observed"] == {"events": 2, "deliveries": 4}
        assert result["created"] == result["replayed"] == 2
        assert result["invalid_created"] == 1
        assert result["errors"] == result["unsent"] == 0
        assert 0.55 <= result["elapsed_s"] < 3
        assert "http" not in json.dumps(result)
