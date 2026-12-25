"""A single producer never waits for space or a response."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from math import ceil
from uuid import uuid4

import httpx

from .plan import Arrival, Config, plan


@dataclass
class Attempt:
    event: Arrival
    status: str = "deadline"
    started: float | None = None
    event_id: int | None = None


Send = Callable[[Arrival, int | None], Awaitable[int]]


async def deliver(item: Attempt, items: list[Attempt], send: Send, elapsed):
    source = item.event.source
    event_id = None if source is None else items[source].event_id
    if source is not None and event_id is None:
        item.status = "source_unavailable"
        return
    item.started = elapsed()
    item.status = "cancelled"
    try:
        item.event_id = await send(item.event, event_id)
        item.status = "created" if source is None else "replayed"
    except httpx.HTTPStatusError as exc:
        item.status = f"http_{exc.response.status_code}"
    except httpx.RequestError:
        item.status = "transport"
    except ValueError, TypeError, KeyError, IndexError:
        item.status = "bad_response"


async def produce(items, queue, cfg, elapsed, sleep):
    for item in items:
        delay = item.event.offset - elapsed()
        if delay > 0:
            await sleep(delay)
        if elapsed() >= cfg.duration:
            break
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            item.status = "queue_full"


async def run(cfg: Config, send: Send):
    items = [Attempt(event) for event in plan(cfg)]
    queue: asyncio.Queue[Attempt] = asyncio.Queue(cfg.queue)
    loop = asyncio.get_running_loop()
    start = loop.time()

    def elapsed():
        return loop.time() - start

    async def consume():
        while True:
            item = await queue.get()
            try:
                await deliver(item, items, send, elapsed)
            finally:
                queue.task_done()

    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(consume()) for _ in range(cfg.workers)]
        try:
            async with asyncio.timeout_at(start + cfg.duration + cfg.drain):
                await produce(items, queue, cfg, elapsed, asyncio.sleep)
                async with asyncio.timeout(cfg.drain):
                    await queue.join()
        except TimeoutError:
            pass
        finally:
            for worker in workers:
                worker.cancel()
    return report(cfg, items, elapsed())


def report(cfg: Config, items: list[Attempt], elapsed: float):
    counts = Counter(a.status for a in items)
    unsent = sum(a.started is None for a in items)
    starts = [a.started for a in items if a.started is not None]
    lags = sorted(
        max(0, (a.started - a.event.offset) * 1000)
        for a in items
        if a.started is not None
    )
    planned = Counter(int(a.event.offset) for a in items)
    sent = Counter(int(t) for t in starts)
    seconds = max(ceil(cfg.duration), max(sent, default=-1) + 1)
    originals = [a for a in items if a.event.source is None]
    return {
        "run_id": uuid4().hex,
        "config": cfg.model_dump(),
        "elapsed_s": elapsed,
        "planned": len(items),
        "sent": len(starts),
        "created": counts["created"],
        "replayed": counts["replayed"],
        "unsent": unsent,
        "errors": len(starts) - counts["created"] - counts["replayed"],
        "outcomes": dict(counts),
        "late": sum(lag > cfg.late_ms for lag in lags),
        "lag_ms": {
            f"p{p}": lags[ceil(len(lags) * p / 100) - 1] if lags else None
            for p in (50, 95, 99, 100)
        },
        "repeat_planned": len(items) - len(originals),
        "invalid_planned": sum(a.event.invalid for a in originals),
        "invalid_created": sum(
            a.event.invalid and a.status == "created" for a in originals
        ),
        "per_second": [
            {"second": i, "planned": planned[i], "sent": sent[i]}
            for i in range(seconds)
        ],
    }
