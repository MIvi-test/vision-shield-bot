"""Execute a validated plan with a shared deadline and independent teardown."""

import asyncio
import operator
import time
from contextlib import AsyncExitStack
from typing import Protocol
from uuid import uuid4

import httpx

from .emulator import Violation, local_emulator, validate_state
from .loader import Invalid, Plan

COMPARE = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "gte": operator.ge,
    "lt": operator.lt,
    "lte": operator.le,
}


class Adapter(Protocol):
    async def action(self, step: dict, label: str, record: dict): ...
    async def observe(self, key: str) -> int: ...
    async def check_history(self, record: dict): ...


class Finished(Exception):
    """Stop the remaining sequence, including siblings, then check assertions."""


def failure(exc: Exception) -> tuple[int, str]:
    if isinstance(exc, ExceptionGroup):
        return failure(exc.exceptions[0])
    if isinstance(exc, Violation):
        return 1, str(exc)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return 4, "Истёк дедлайн"
    # Network and SDK error strings can include signed URLs or credentials.
    return 3, type(exc).__name__


async def predicate(adapter: Adapter, condition: dict, record: dict) -> bool:
    actual = await adapter.observe(condition["observation"])
    record.update(condition, actual=actual)
    return COMPARE[condition["op"]](actual, condition["value"])


async def parallel(adapter, step, path, record):
    record["steps"] = [{} for _ in step["parallel"]]
    try:
        async with asyncio.TaskGroup() as group:
            for i, child in enumerate(step["parallel"]):
                group.create_task(
                    step_once(
                        adapter, child, f"{path}.{i + 1}", record["steps"][i], False
                    )
                )
    except* Finished:
        record["finished"] = True
    if record.get("finished"):
        raise Finished


async def step_once(
    adapter: Adapter, step: dict, path: str, record: dict, boundary=True
):
    kind = step.get("action") or next(
        k for k in ("parallel", "wait_for", "finish_if") if k in step
    )
    record.update(path=path, action=kind, status="running")
    started = time.monotonic()
    try:
        timeout = step["timeout_ms"] / 1000 if "timeout_ms" in step else None
        async with asyncio.timeout(timeout):
            if kind == "parallel":
                await parallel(adapter, step, path, record)
            elif kind == "wait_for":
                while not await predicate(adapter, step["wait_for"], record):  # noqa: ASYNC110 - external predicate
                    await asyncio.sleep(0.025)
            elif kind == "finish_if":
                if await predicate(adapter, step["finish_if"], record):
                    raise Finished
            else:
                await adapter.action(step, path, record)
            # Concurrent writes form one transition at the group boundary.
            if boundary:
                await adapter.check_history(record)
        record["status"] = "passed"
    except Finished:
        record["status"] = "finished"
        raise
    except asyncio.CancelledError:
        record["status"] = "cancelled"
        raise
    except Exception as exc:
        record.update(status="failed", error=failure(exc)[1])
        raise
    finally:
        record["elapsed_ms"] = round((time.monotonic() - started) * 1000)


async def execute(adapter: Adapter, scenario: dict, report: dict):
    for i, step in enumerate(scenario["steps"], 1):
        record = {}
        report["steps"].append(record)
        try:
            await step_once(adapter, step, str(i), record)
        except Finished:
            await adapter.check_history(record)
            break
    for condition in scenario["assertions"]:
        check = {}
        report["assertions"].append(check)
        check["passed"] = await predicate(adapter, condition, check)
    if not all(item["passed"] for item in report["assertions"]):
        raise Violation("Не выполнены итоговые проверки")


def outcomes(steps, depth=0):
    if not isinstance(steps, list) or depth > 16:
        raise Invalid("Некорректная структура шагов в отчёте")
    for step in steps:
        if not isinstance(step, dict):
            raise Invalid("Некорректный шаг в отчёте")
        if "steps" in step:
            yield from outcomes(step["steps"], depth + 1)
        else:
            yield {
                k: step[k]
                for k in ("path", "action", "status", "response", "value")
                if k in step
            }


def baseline(plan: Plan, previous: dict | None):
    if previous is None:
        return None
    if not isinstance(previous, dict) or not isinstance(previous.get("snapshot"), dict):
        raise Invalid("В отчёте отсутствует снимок")
    manifest = previous["snapshot"].copy()
    if "state" in manifest:
        validate_state(plan, manifest.pop("state"))
    elif "initialization" in previous:
        raise Invalid("В отчёте отсутствует состояние эмулятора")
    if manifest != plan.snapshot:
        raise Invalid("Сценарий или фикстуры отличаются от исходного запуска")
    code = previous.get("exit_code")
    if type(code) is not int or code not in {0, 1, 3, 4, 5}:
        raise Invalid("В отчёте отсутствует корректный код завершения")
    if code != 0:
        # A failed run provides inputs but is not a trusted expected result.
        return None
    if not isinstance(previous.get("effects"), dict) or not isinstance(
        previous.get("assertions"), list
    ):
        raise Invalid("В отчёте отсутствуют результаты проверок")
    return list(outcomes(previous.get("steps")))


async def run(plan: Plan, previous: dict | None = None) -> dict:
    expected = baseline(plan, previous)
    scenario = plan.scenario
    report = {
        "run_id": uuid4().hex,
        "id": scenario["id"],
        "version": scenario["version"],
        "snapshot": plan.snapshot.copy(),
        "steps": [],
        "assertions": [],
        "exit_code": 0,
    }
    stack = AsyncExitStack()
    if previous is not None:
        report["replay_match"] = None
    started = time.monotonic()
    adapter = None
    try:
        async with asyncio.timeout(scenario["timeout_ms"] / 1000):
            adapter = await stack.enter_async_context(local_emulator(plan))
            if previous is not None and "state" in previous["snapshot"]:
                await adapter.restore(previous["snapshot"]["state"])
                mode = "restore"
            else:
                await adapter.setup()
                mode = "setup"
            report["snapshot"]["state"] = await adapter.checkpoint()
            report["initialization"] = mode
            await execute(adapter, scenario, report)
            report["effects"] = await adapter.effects()
            if previous is not None and expected is not None:
                matches = (
                    previous.get("effects") == report["effects"]
                    and previous.get("assertions") == report["assertions"]
                    and expected == list(outcomes(report["steps"]))
                )
                report["replay_match"] = matches
                if not matches:
                    raise Violation("Результат отличается от исходного запуска")
    except Exception as exc:
        report["exit_code"], report["error"] = failure(exc)
        if adapter is not None and "effects" not in report:
            try:
                async with asyncio.timeout(1):
                    report["effects"] = await adapter.effects()
            except Exception as diagnostic:
                report["diagnostic_error"] = type(diagnostic).__name__
    finally:
        try:
            async with asyncio.timeout(5):
                await stack.aclose()
            report["cleanup"] = "passed"
        except Exception as exc:
            report["cleanup"] = "failed"
            report["cleanup_error"] = type(exc).__name__
            report["exit_code"] = report["exit_code"] or 5
    report["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return report
