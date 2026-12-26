"""Compute arrivals and identities independently of the transport."""

from dataclasses import dataclass
from math import sqrt
from random import Random
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    profile: Literal["constant", "poisson", "burst", "ramp-up"] = "constant"
    seed: int = Field(default=17, ge=0, le=2**63 - 1)
    duration: float = Field(default=5, gt=0, le=300)
    limit: int = Field(default=2048, ge=1, le=2048)
    rate: float = Field(default=10, ge=0.01, le=10000)
    end_rate: float = Field(default=50, ge=0.01, le=10000)
    burst_size: int = Field(default=20, ge=1, le=2048)
    window_ms: int = Field(default=100, ge=1, le=1000)
    users: int = Field(default=8, ge=1, le=128)
    invalid: float = Field(default=0.1, ge=0, le=1)
    repeat: float = Field(default=0.1, ge=0, le=1)
    queue: int = Field(default=32, ge=1, le=512)
    workers: int = Field(default=4, ge=1, le=16)
    late_ms: int = Field(default=20, ge=0, le=10000)
    drain: float = Field(default=2, gt=0, le=10)

    @model_validator(mode="after")
    def increasing(self):
        if self.profile == "ramp-up" and self.end_rate <= self.rate:
            raise ValueError("end_rate must exceed rate")
        return self


@dataclass(frozen=True)
class Arrival:
    offset: float
    user: int
    invalid: bool
    source: int | None = None


def offsets(cfg: Config) -> list[float]:
    rng = Random(cfg.seed)  # noqa: S311 - reproducible workload
    times = []
    t = 0.0
    for i in range(cfg.limit):
        match cfg.profile:
            case "constant":
                t = i / cfg.rate
            case "poisson":
                t += rng.expovariate(cfg.rate)
            case "burst":
                second, index = divmod(i, cfg.burst_size)
                t = second + index * cfg.window_ms / (1000 * cfg.burst_size)
            case "ramp-up":
                # Invert i = rate*t + slope*t²/2 without subtracting close roots.
                slope = (cfg.end_rate - cfg.rate) / cfg.duration
                t = 2 * i / (cfg.rate + sqrt(cfg.rate**2 + 2 * slope * i))
        if t >= cfg.duration:
            break
        times.append(t)
    return times


def plan(cfg: Config) -> list[Arrival]:
    times = offsets(cfg)
    n = len(times)
    if not n:
        return []
    rng = Random(cfg.seed + 1)  # noqa: S311 - independent of arrival times
    repeats = set(rng.sample(range(1, n), min(n - 1, round(n * cfg.repeat))))
    originals = [i for i in range(n) if i not in repeats]
    invalid = set(rng.sample(originals, round(len(originals) * cfg.invalid)))
    result: list[Arrival] = []
    available = []
    for i, t in enumerate(times):
        if i in repeats:
            source = rng.choice(available)
            original = result[source]
            result.append(Arrival(t, original.user, original.invalid, source))
        else:
            result.append(Arrival(t, 2001 + rng.randrange(cfg.users), i in invalid))
            available.append(i)
    return result
