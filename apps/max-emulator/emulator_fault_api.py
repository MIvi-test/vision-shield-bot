"""Management methods mounted under the existing authenticated test router."""

import asyncio
from pathlib import Path
from threading import Lock

from emulator_fault_models import Activation, Key, Limits, Profile, Rule
from emulator_fault_store import MAX_BYTES, encode_profile, load_profile, save_profile
from emulator_faults import Engine, conflict
from emulator_models import MaxError
from fastapi import APIRouter
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class ProfileBodyLimit:
    """Bound JSON before FastAPI buffers the body, including chunked requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(
            ("/__test__/fault", "/__test__/rate-limits")
        ):
            await self.app(scope, receive, send)
            return
        total = 0

        async def bounded() -> Message:
            nonlocal total
            message = await receive()
            total += len(message.get("body", b""))
            if total > MAX_BYTES:
                raise HTTPException(413, "Profile exceeds size limit")
            return message

        await self.app(scope, bounded, send)


async def validate_size(engine: Engine, profile: Profile) -> None:
    revision = engine.revision
    await asyncio.to_thread(encode_profile, profile)
    if revision != engine.revision:
        raise conflict()


def find(engine: Engine, key: str) -> Rule:
    for rule in engine.profile.rules:
        if rule.id == key:
            return rule
    raise MaxError(404, "rule.missing", "Unknown rule")


class RuleStatus(Rule):
    matched: int
    triggered: int


def describe(engine: Engine, rule: Rule) -> RuleStatus:
    counts = engine.counts[rule.id]
    return RuleStatus(
        **rule.model_dump(), matched=counts.matched, triggered=counts.triggered
    )


async def update(
    engine: Engine, rules: list[Rule], reset_id: str | None = None
) -> None:
    try:
        candidate = Profile.model_validate(
            {**engine.profile.model_dump(), "rules": rules}
        )
    except ValidationError:
        raise MaxError(422, "profile.invalid", "Invalid rule list") from None
    await validate_size(engine, candidate)
    engine.install(candidate, reset_rules={reset_id} if reset_id else None)


def profile_origins(profile: Profile) -> dict[str, dict[str, dict[str, str]]]:
    rules = {}
    for rule in profile.rules:
        action = rule.action.type
        rules[rule.id] = {
            "status": "documented" if action == "rate_limited" else "synthetic",
            "code": "documented" if action == "attachment_not_ready" else "synthetic",
            "body": "synthetic",
            "headers": "synthetic",
            "algorithm": "synthetic",
        }
    limits = {
        budget.id: {
            "status": "documented",
            "code": "synthetic",
            "body": "synthetic",
            "headers": "synthetic",
            "algorithm": "synthetic",
        }
        for budget in profile.limits
    }
    return {"rules": rules, "limits": limits}


async def publish_profile(
    engine: Engine, body: Profile, reset: bool = False
) -> Profile:
    await validate_size(engine, body)
    engine.install(
        body, reset_rules=set(engine.counts) if reset else None, reset_limits=reset
    )
    return body


def register_rules(router: APIRouter, engine: Engine) -> None:
    @router.get("/faults")
    async def list_rules() -> list[RuleStatus]:
        return [describe(engine, rule) for rule in engine.profile.rules]

    @router.post("/faults", status_code=201)
    async def create_rule(body: Rule) -> RuleStatus:
        if any(rule.id == body.id for rule in engine.profile.rules):
            raise MaxError(409, "rule.exists", "Duplicate rule")
        await update(engine, [*engine.profile.rules, body])
        return describe(engine, body)

    @router.get("/faults/{key}")
    async def get_rule(key: Key) -> RuleStatus:
        return describe(engine, find(engine, key))

    @router.put("/faults/{key}")
    async def replace_rule(key: Key, body: Rule, reset: bool = False) -> RuleStatus:
        find(engine, key)
        if body.id != key:
            raise MaxError(422, "rule.id", "ID mismatch")
        await update(
            engine,
            [body if rule.id == key else rule for rule in engine.profile.rules],
            key if reset else None,
        )
        return describe(engine, body)

    @router.patch("/faults/{key}")
    async def activate(key: Key, body: Activation) -> RuleStatus:
        return await replace_rule(
            key, find(engine, key).model_copy(update={"enabled": body.enabled})
        )

    @router.delete("/faults/{key}")
    async def remove(key: Key) -> RuleStatus:
        rule = find(engine, key)
        await update(engine, [item for item in engine.profile.rules if item.id != key])
        return describe(engine, rule)

    @router.post("/faults/{key}/reset")
    async def clear_counter(key: Key) -> dict[str, str]:
        engine.reset_rule(key)
        return {"id": key}


def register_limits(router: APIRouter, engine: Engine) -> None:
    @router.get("/rate-limits")
    async def limits() -> Limits:
        return engine.profile.limits

    @router.put("/rate-limits")
    async def replace_limits(body: Limits, reset: bool = False) -> Limits:
        if len({budget.id for budget in body}) != len(body):
            raise MaxError(422, "budget.id", "Duplicate budget")
        candidate = engine.profile.model_copy(update={"limits": body})
        await validate_size(engine, candidate)
        engine.install(candidate, reset_limits=reset)
        return body

    @router.post("/rate-limits/reset")
    async def clear_limits() -> Limits:
        engine.install(engine.profile, reset_limits=True)
        return engine.profile.limits


def register_profile(router: APIRouter, engine: Engine) -> None:
    @router.get("/fault-profile")
    async def profile() -> Profile:
        return engine.profile

    @router.get("/fault-profile/origins")
    async def origins() -> dict[str, dict[str, dict[str, str]]]:
        return profile_origins(engine.profile)

    @router.put("/fault-profile")
    async def publish(body: Profile, reset: bool = False) -> Profile:
        return await publish_profile(engine, body, reset)

    @router.post("/fault-profile/reset")
    async def clear_runtime() -> Profile:
        return await publish(engine.profile, True)


def register_storage(router: APIRouter, engine: Engine, path: Path | None) -> None:
    disk = asyncio.Lock()
    # Cancelling the coroutine releases the asyncio lock while its worker can
    # still be writing. Serialize actual IO and reject superseded writes.
    io_lock = Lock()
    saved_revision = -1

    def write(target: Path, profile: Profile, revision: int) -> None:
        nonlocal saved_revision
        with io_lock:
            if revision < saved_revision:
                raise conflict()
            save_profile(target, profile)
            saved_revision = revision

    def read(target: Path) -> Profile:
        with io_lock:
            return load_profile(target)

    def configured_path() -> Path:
        if path is None:
            raise MaxError(409, "profile.disabled", "No server profile path configured")
        return path

    @router.post("/fault-profile/save")
    async def save() -> dict[str, int]:
        async with disk:
            revision = engine.revision
            await asyncio.to_thread(write, configured_path(), engine.profile, revision)
            return {"saved_revision": revision}

    @router.post("/fault-profile/reload")
    async def reload_profile(reset: bool = False) -> Profile:
        async with disk:
            revision = engine.revision
            candidate = await asyncio.to_thread(read, configured_path())
            if revision != engine.revision:
                raise conflict()
            return await publish_profile(engine, candidate, reset)


def fault_router(engine: Engine, path: Path | None) -> APIRouter:
    router = APIRouter()
    register_rules(router, engine)
    register_limits(router, engine)
    register_profile(router, engine)
    register_storage(router, engine, path)
    return router
