"""Configuration snapshots and shared counters, owned by one ASGI event loop."""

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic

from emulator_fault_models import (
    Abort,
    Action,
    Bucket,
    Delay,
    Phase,
    Profile,
    Rule,
    Window,
)
from emulator_models import MaxError
from emulator_mutations import Mutation
from emulator_rate_limits import Limiter


@dataclass
class Counts:
    rule: Rule
    since: float
    matched: int = 0
    triggered: int = 0


def sample(seed: int, key: str, number: int, purpose: str) -> float:
    raw = f"{seed}:{key}:{number}:{purpose}".encode()
    return (int.from_bytes(hashlib.sha256(raw).digest()[:8], "big") >> 11) / 2**53


def conflict() -> MaxError:
    return MaxError(409, "profile.conflict", "Reset required or requests in progress")


def index_rules(profile: Profile) -> dict[str, list[Rule]]:
    index: dict[str, list[Rule]] = {}
    for rule in sorted(profile.rules, key=lambda item: (-item.priority, item.id)):
        if rule.enabled:
            for operation in rule.match.operations:
                index.setdefault(operation, []).append(rule)
    return index


class Engine:
    """All changes are synchronous. No await between validation and publication."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.profile = Profile()
        self.counts: dict[str, Counts] = {}
        self.budgets: dict[str, Window | Bucket] = {}
        self.limiter = Limiter()
        self.active: Counter[str] = Counter()
        self.revision = 0
        self.index: dict[str, list[Rule]] = {}

    def install(
        self,
        profile: Profile,
        *,
        reset_rules: set[str] | None = None,
        reset_limits: bool = False,
    ) -> None:
        reset_rules = reset_rules or set()
        if any(self.active[key] for key in reset_rules) or (
            reset_limits and self.active["/limits"]
        ):
            raise conflict()
        counts = {
            key: value for key, value in self.counts.items() if key not in reset_rules
        }
        budgets = {} if reset_limits else self.budgets.copy()
        for rule in profile.rules:
            old = counts.get(rule.id)
            if old:
                if old.rule.counter_key() != rule.counter_key():
                    raise conflict()
            else:
                counts[rule.id] = Counts(rule, self.clock())
        for budget in profile.limits:
            if budget.id in budgets:
                previous_budget = budgets[budget.id]
                skip = {"enabled", "retry_after"}
                if previous_budget.model_dump(exclude=skip) != budget.model_dump(
                    exclude=skip
                ):
                    raise conflict()
            budgets[budget.id] = budget
        if len(counts) > 256 or len(budgets) > 32:
            raise MaxError(409, "profile.capacity", "Reset retired IDs first")
        if reset_limits:
            self.limiter = Limiter()
        self.counts = counts
        self.budgets = budgets
        self.index = index_rules(profile)
        self.profile = profile
        self.revision += 1

    def reset_rule(self, key: str) -> None:
        if key not in self.counts:
            raise MaxError(404, "rule.missing", "Unknown rule")
        self.install(self.profile, reset_rules={key})

    def hold(self, keys: list[str], change: int) -> None:
        # Keep counter identity across deletes and configuration swaps.
        for key in keys:
            self.active[key] += change
            if not self.active[key]:
                del self.active[key]

    def matching(
        self, operation: str, fields: dict[str, int | str], query: dict[str, str]
    ) -> list[Rule]:
        return [r for r in self.index.get(operation, []) if r.matches(fields, query)]

    def choose(
        self,
        seed: int,
        phase: Phase,
        rules: list[Rule],
        file_size: int = 0,
        *,
        result: object = None,
    ) -> Action | None:
        now = self.clock()
        selected = None
        for rule in rules:
            if rule.phase != phase:
                continue
            if isinstance(rule.action, Abort) and rule.action.after_bytes >= file_size:
                continue
            if isinstance(rule.action, Mutation) and not rule.action.applies(result):
                continue
            counter = self.counts[rule.id]
            if rule.ttl_ms is not None and now >= counter.since + rule.ttl_ms / 1000:
                continue
            counter.matched += 1
            if selected is not None or rule.occurrence not in (None, counter.matched):
                continue
            if rule.max_triggers is not None and counter.triggered >= rule.max_triggers:
                continue
            if (
                sample(seed, rule.id, counter.matched, "probability")
                >= rule.probability
            ):
                continue
            counter.triggered += 1
            selected = rule.action
            if isinstance(selected, Delay) and selected.jitter_ms:
                jitter = int(
                    sample(seed, rule.id, counter.matched, "jitter")
                    * (selected.jitter_ms + 1)
                )
                selected = selected.model_copy(
                    update={"delay_ms": selected.delay_ms + jitter}
                )
        return selected
