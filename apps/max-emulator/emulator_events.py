"""Event identity and the independent, bounded journal of polling deliveries."""

import asyncio
import heapq
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice

from emulator_models import DeliveryOptions, DeliveryRetention, MaxError

MAX_EVENTS = 4096
MAX_PENDING = 2048
MAX_POLLS = 128


@dataclass(frozen=True)
class Event:
    id: int
    update: dict


@dataclass
class Delivery:
    event: Event
    due: float
    marker: int | None = None


class EventLog:
    """The owner holds the state condition while accessing the journal."""

    def __init__(
        self, changed: asyncio.Condition, clock: Callable[[], float], *, extended: bool
    ) -> None:
        self.changed = changed
        self.clock = clock
        self.events: dict[int, Event] = {}
        self.pending: list[tuple[float, int, Delivery]] = []
        self.journal: deque[Delivery] = deque()
        self.marker = 0
        self.serial = 0
        self.active_polls = 0
        self.retention = DeliveryRetention(count=512 if extended else 2048)

    @property
    def floor(self) -> int:
        return self.marker - len(self.journal)

    def check_capacity(self, count: int, options: list[DeliveryOptions]) -> None:
        if len(self.events) + count > MAX_EVENTS:
            raise MaxError(429, "emulator.capacity", "Event capacity exhausted")
        self.refresh()
        additions = sum(bool(option.delay_ms) for option in options)
        if len(self.pending) + additions > MAX_PENDING:
            raise MaxError(
                429, "emulator.capacity", "Pending delivery capacity exhausted"
            )

    def add(self, update: dict) -> Event:
        event = Event(len(self.events) + 1, update)
        self.events[event.id] = event
        return event

    def get(self, event_id: int) -> Event:
        event = self.events.get(event_id)
        if event is None:
            raise MaxError(404, "event.not.found", "Unknown test event")
        return event

    def schedule(self, entries: list[tuple[Event, DeliveryOptions]]) -> list[Delivery]:
        now = self.clock()
        deliveries = []
        for event, options in entries:
            delivery = Delivery(event, now + options.delay_ms / 1000)
            deliveries.append(delivery)
            if not options.drop:
                self.serial += 1
                heapq.heappush(self.pending, (delivery.due, self.serial, delivery))
        self.refresh(now)
        self.changed.notify_all()
        return deliveries

    def refresh(self, now: float | None = None) -> None:
        if now is None:
            now = self.clock()
        while self.pending and self.pending[0][0] <= now:
            _, _, delivery = heapq.heappop(self.pending)
            self.marker += 1
            delivery.marker = self.marker
            self.journal.append(delivery)
        ttl = self.retention.ttl_ms
        while self.journal and (
            len(self.journal) > self.retention.count
            or (ttl is not None and self.journal[0].due + ttl / 1000 <= now)
        ):
            self.journal.popleft()

    def clear_deliveries(self) -> None:
        self.refresh()
        self.journal.clear()
        self.changed.notify_all()

    def set_retention(self, retention: DeliveryRetention) -> None:
        self.refresh()
        self.retention = retention
        self.refresh()
        self.changed.notify_all()

    def summary(self, event_id: int) -> dict:
        event = self.get(event_id)
        self.refresh()
        return {
            "event_id": event.id,
            "update": event.update,
            "markers": [item.marker for item in self.journal if item.event is event],
            "pending": sum(item.event is event for _, _, item in self.pending),
        }

    async def poll(
        self, marker: int | None, limit: int, timeout: int, types: set[str]
    ) -> dict:
        if self.active_polls >= MAX_POLLS:
            raise MaxError(429, "emulator.capacity", "Polling capacity exhausted")
        self.active_polls += 1
        try:
            return await self._poll(marker, limit, timeout, types)
        finally:
            self.active_polls -= 1

    async def _poll(
        self, marker: int | None, limit: int, timeout: int, types: set[str]
    ) -> dict:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        now = self.clock()
        delivery_deadline = now + timeout
        self.refresh(now)
        cursor = max(self.marker - 1, self.floor) if marker is None else marker
        if cursor > self.marker:
            raise MaxError(400, "marker.invalid", "Unknown marker")
        while True:
            self.refresh(min(now, delivery_deadline))
            floor = self.floor
            if cursor < floor:
                raise MaxError(409, "marker.expired", f"Old marker; resume at {floor}")
            updates = []
            for delivery in islice(self.journal, cursor - floor, None):
                # Another request may have already materialized later deliveries.
                if delivery.due > delivery_deadline:
                    break
                cursor += 1
                event = delivery.event.update
                if not types or event["update_type"] in types:
                    updates.append(event)
                    if len(updates) == limit:
                        break
            remaining = deadline - loop.time()
            if updates or remaining <= 0 or now >= delivery_deadline:
                return {"updates": updates, "marker": cursor}
            if self.pending:
                remaining = min(remaining, self.pending[0][0] - now)
            try:
                await asyncio.wait_for(self.changed.wait(), remaining)
            except TimeoutError:
                # Either a delivery became eligible or the polling window closed.
                pass
            now = self.clock()
