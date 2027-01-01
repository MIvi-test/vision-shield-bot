"""Single-loop atomic admission with integer nanosecond accounting."""

from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from heapq import heappop, heappush
from itertools import count

from emulator_fault_models import Bucket, Limits, Window
from emulator_models import MaxError

SECOND = 1_000_000_000
MAX_KEYS = 4096
MAX_TIMESTAMPS = 262144
Recipient = tuple[str, int]
BudgetKey = tuple[str, int, Recipient | None]


def ceil_div(value: int, divisor: int) -> int:
    return -(-value // divisor)


@dataclass(slots=True)
class Usage:
    budget: Window | Bucket
    times: deque[int] = field(default_factory=deque)
    debt: int = 0
    updated: int = 0
    token: int = 0
    refill: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.budget, Bucket):
            # One token costs denominator * SECOND units. Each ns repays numerator.
            rate = Fraction(str(self.budget.refill_per_second))
            self.token = rate.denominator * SECOND
            self.refill = rate.numerator

    def expire(self, now: int) -> int:
        previous = len(self.times)
        while self.times and self.times[0] <= now:
            self.times.popleft()
        if self.refill:
            self.debt = max(0, self.debt - (now - self.updated) * self.refill)
            self.updated = now
        return previous - len(self.times)

    def wait_ns(self, now: int) -> int:
        if isinstance(self.budget, Window):
            return self.times[0] - now if len(self.times) >= self.budget.limit else 0
        self.expire(now)
        excess = self.debt - (self.budget.capacity - 1) * self.token
        return ceil_div(max(0, excess), self.refill)

    def spend(self, now: int) -> None:
        if isinstance(self.budget, Window):
            self.times.append(now + self.budget.window_ms * 1_000_000)
        else:
            self.debt += self.token

    def next_expiry(self) -> int:
        return (
            self.times[0]
            if self.times
            else self.updated + ceil_div(self.debt, self.refill)
        )


class Limiter:
    def __init__(self) -> None:
        self.keys: dict[BudgetKey, Usage] = {}
        self.timestamps = 0
        self.expiries: list[tuple[int, int, BudgetKey]] = []
        self.order = count()

    def collect(self, now: int) -> None:
        # Keep a single wakeup per key. A bucket may have been spent again.
        while self.expiries and self.expiries[0][0] <= now:
            _, _, key = heappop(self.expiries)
            usage = self.keys[key]
            self.timestamps -= usage.expire(now)
            if usage.times or usage.debt:
                heappush(self.expiries, (usage.next_expiry(), next(self.order), key))
            else:
                del self.keys[key]

    def admit(
        self,
        limits: Limits,
        bot: int,
        operation: str,
        recipient: Recipient | None,
        clock: float,
    ) -> tuple[bool, int | None]:
        now = round(clock * SECOND)
        self.collect(now)
        pending: dict[BudgetKey, Usage] = {}
        wait = 0
        header = False
        for budget in limits:
            if not budget.applies(operation):
                continue
            key = (budget.id, bot, recipient if budget.scope == "recipient" else None)
            usage = self.keys.get(key) or Usage(budget)
            delay = usage.wait_ns(now)
            if delay:
                wait = max(wait, delay)
                header |= budget.retry_after
            pending[key] = usage
        if wait:
            return False, ceil_div(wait, SECOND) if header else None
        added = sum(isinstance(item.budget, Window) for item in pending.values())
        if (
            len(self.keys) + len(pending.keys() - self.keys.keys()) > MAX_KEYS
            or self.timestamps + added > MAX_TIMESTAMPS
        ):
            raise MaxError(503, "emulator.capacity", "Budget storage limit reached")
        self.timestamps += added
        for key, usage in pending.items():
            usage.spend(now)
            if key not in self.keys:
                self.keys[key] = usage
                heappush(self.expiries, (usage.next_expiry(), next(self.order), key))
        return True, None
