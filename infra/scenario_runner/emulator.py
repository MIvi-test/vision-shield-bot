"""One disposable loopback emulator per run. Only public APIs are observed."""

import asyncio
import hashlib
import json
import secrets
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from emulator_fault_models import Profile
from emulator_models import PERMISSIONS, UploadConfiguration
from max_emulator import create_app
from maxapi import Bot
from maxapi.client.default import DefaultConnectionProperties
from maxapi.types.input_media import InputMediaBuffer

from .loader import Invalid, Plan


class Violation(Exception):
    """An expected effect or response was not observed."""


def initial_state(plan: Plan) -> dict:
    """The only portable checkpoint is the boundary before step one."""
    setup = plan.scenario["setup"]
    return {
        "version": 1,
        "user_id": setup["user_id"],
        "channel": {
            "chat_id": setup["channel_id"],
            "owner_id": setup["user_id"],
            "title": "Scenario",
            "type": "channel",
            "permissions": list(PERMISSIONS),
            "is_admin": True,
        },
        "files": [
            {"name": name, "size": len(data), "sha256": plan.snapshot["fixtures"][name]}
            for name, data in plan.files.items()
        ],
    }


def validate_state(plan: Plan, state: dict) -> None:
    # JSON comparison distinguishes booleans from integers and rejects extra fields.
    if json.dumps(state, sort_keys=True) != json.dumps(
        initial_state(plan), sort_keys=True
    ):
        raise Invalid("Снимок состояния не соответствует сценарию")


@asynccontextmanager
async def local_emulator(plan: Plan):
    token, control = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(
            token, management_token=control, public_origin=origin, environment={}
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                access_log=False,
                log_config=None,
                log_level="critical",
                timeout_graceful_shutdown=1,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Server failed to start")
                await asyncio.sleep(0.01)
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as http:
                bot = Bot(
                    token=token,
                    auto_requests=False,
                    after_upload_attempts=1,
                    default_connection=DefaultConnectionProperties(max_retries=0),
                )
                bot.set_api_url(origin)
                try:
                    yield Emulator(plan, http, bot, token, control)
                finally:
                    await bot.close_session()
        finally:
            server.should_exit = True
            try:
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)


class Emulator:
    def __init__(
        self, plan: Plan, http: httpx.AsyncClient, bot: Bot, token: str, control: str
    ):
        self.plan = plan
        self.http = http
        self.bot = bot
        self.auth = {"Authorization": token}
        self.control = {"X-Emulator-Token": control}
        setup = plan.scenario["setup"]
        self.channel = setup["channel_id"]
        self.user = setup["user_id"]
        self.files = {}
        self.events = {}
        self.uploads = {}
        self.posts = {}
        # Step paths are stable labels even when MAX assigns IDs in a different order.
        self.expected: dict[str, str] = {}
        self.mids: dict[str, str] = {}
        self.checked = set()

    async def api(self, path, body=None):
        response = await self.http.request(
            "GET" if body is None else "POST",
            "/__test__" + path,
            headers=self.control,
            json=body,
        )
        return response.raise_for_status().json()

    async def setup(self):
        await self.api("/users", {"user_id": self.user})
        await self.api(
            "/channels",
            {"chat_id": self.channel, "owner_id": self.user, "title": "Scenario"},
        )
        for name in self.plan.files:
            await self.register(name)

    async def register(self, name: str):
        response = await self.http.post(
            "/__test__/files",
            params={"name": name},
            headers=self.control,
            content=self.plan.files[name],
        )
        self.files[name] = response.raise_for_status().json()["file_id"]

    async def default_configuration(self) -> bool:
        return await self.api("/fault-profile") == Profile().model_dump(
            mode="json"
        ) and await self.api("/configuration") == UploadConfiguration().model_dump(
            mode="json"
        )

    async def checkpoint(self) -> dict:
        state = await self.api("/state")
        users = (await self.api("/users"))["users"]
        channels = (await self.api("/channels"))["channels"]
        files = (await self.api("/files"))["files"]
        if (
            len(users) != 1
            or len(channels) != 1
            or not await self.default_configuration()
        ):
            raise Violation("Неверное начальное состояние эмулятора")
        counts = {"users": len(users), "channels": len(channels), "files": len(files)}
        if any(value != counts.get(key, 0) for key, value in state.items()):
            raise Violation("Снимок доступен только до первого шага")
        snapshot = {
            "version": 1,
            "user_id": users[0]["user_id"],
            "channel": channels[0],
            "files": [
                {key: item[key] for key in ("name", "size", "sha256")} for item in files
            ],
        }
        try:
            validate_state(self.plan, snapshot)
        except Invalid as exc:
            raise Violation("Начальное состояние отличается от сценария") from exc
        return snapshot

    async def restore(self, snapshot: dict):
        validate_state(self.plan, snapshot)
        if (
            any((await self.api("/state")).values())
            or not await self.default_configuration()
        ):
            raise Violation("Для восстановления нужен чистый эмулятор")
        await self.api("/users", {"user_id": snapshot["user_id"]})
        await self.api("/channels", snapshot["channel"])
        for item in snapshot["files"]:
            await self.register(item["name"])

    async def history(self):
        result = await self.api(f"/channels/{self.channel}/messages?count=100")
        return [message["body"] for message in result["messages"]]

    async def observe(self, key: str) -> int:
        if key == "channel.posts_count":
            return len(await self.history())
        group, ref, *rest = key.split(".")
        if group == "state":
            return (await self.api("/state"))[ref]
        if group == "faults":
            return (await self.api(f"/faults/{ref}"))[rest[0]]
        event_id = self.events[ref]["event_id"]
        return len((await self.api(f"/events/{event_id}"))["markers"])

    async def incoming(self, args):
        event = {"type": "message_created", "user_id": self.user}
        if "fixture" in args:
            event["file_id"] = self.files[args["fixture"]]
        else:
            event["text"] = args["text"]
        created = (await self.api("/events", {"events": [event]}))["events"][0]
        if args.get("ref"):
            self.events[args["ref"]] = created

    async def replay_event(self, ref):
        original = self.events[ref]
        replay = await self.api(f"/events/{original['event_id']}/replay", {})
        if (
            any(original[k] != replay[k] for k in ("event_id", "update"))
            or replay["marker"] <= original["marker"]
        ):
            raise Violation(
                "Повтор события изменил идентичность или не продвинул marker"
            )
        self.events[ref] = replay

    async def publish(self, args, label, record):
        attachment, name = self.uploads[args["ref"]]
        if args.get("expected_error") is None:
            result = await self.bot.send_message(
                chat_id=self.channel, text=label, attachments=[attachment]
            )
            if not result or not result.message.body or not result.message.body.mid:
                raise Violation("SDK не вернул ID поста")
            self.mids[label] = result.message.body.mid
            if args.get("post"):
                self.posts[args["post"]] = label
            record["response"] = "sent"
        else:
            # One request, no SDK retries. A timeout alone says nothing about the post.
            try:
                response = await self.http.post(
                    "/messages",
                    params={"chat_id": self.channel},
                    headers=self.auth,
                    json={
                        "text": label,
                        "attachments": [attachment.model_dump(mode="json")],
                    },
                    timeout=args.get("request_timeout_ms", 1000) / 1000,
                )
                record["response"] = response.status_code
            except httpx.ReadTimeout:
                record["response"] = "timeout"
                # The handler may still commit a post after its client disconnected.
                # The enclosing step/group deadline also bounds this wait.
                while (await self.api("/state"))["active_faults"]:  # noqa: ASYNC110 - remote HTTP state
                    await asyncio.sleep(0.025)
            record["expected_response"] = args["expected_error"]
            if record["response"] != args["expected_error"]:
                raise Violation("Неожиданный ответ на публикацию")
        if args.get("expect_post") is not False:
            self.expected[label] = self.plan.snapshot["fixtures"][name]

    async def action(self, step: dict, label: str, record: dict):
        args = step.get("params", {})
        ref = args.get("ref")
        match step["action"]:
            case "send_text" | "send_photo":
                await self.incoming(args)
            case "replay_event":
                await self.replay_event(ref)
            case "upload_photo":
                name = args["fixture"]
                attachment = await self.bot.upload_media(
                    InputMediaBuffer(self.plan.files[name], filename=name, type="image")
                )
                self.uploads[ref] = (attachment, name)
            case "publish_photo":
                await self.publish(args, label, record)
            case "delete_post":
                post = self.posts[ref]
                if not (await self.bot.delete_message(self.mids[post])).success:
                    raise Violation("Пост не удалён")
                self.expected.pop(post, None)
            case "read_history":
                result = await self.bot.get_messages(chat_id=self.channel, count=100)
                ids = {m.body.mid for m in result.messages if m.body}
                if len(ids) != len(result.messages) or ids != {
                    self.mids[label] for label in self.expected
                }:
                    raise Violation("История SDK отличается от ожидаемой")
                record["posts"] = len(ids)
            case "install_fault":
                await self.api("/faults", args)
            case "observe":
                record["value"] = await self.observe(args["observation"])
            case _:
                raise ValueError("Unknown action")

    async def check_history(self, record: dict):
        items = await self.history()
        record["posts"] = len(items)
        if sorted(body["text"] for body in items) != sorted(self.expected):
            raise Violation("Состав постов в канале отличается от ожидаемого")
        if len({body["mid"] for body in items}) != len(items):
            raise Violation("Повторный ID публикации")
        for body in items:
            label = body["text"]
            if self.mids.setdefault(label, body["mid"]) != body["mid"]:
                raise Violation("Изменился ID публикации")
            attachments = body.get("attachments", [])
            if len(attachments) != 1 or attachments[0]["type"] != "image":
                raise Violation("В публикации должно быть одно фото")
            url = attachments[0]["payload"]["url"]
            if not url.startswith(str(self.http.base_url.join("/uploaded-media/"))):
                raise Violation("Неожиданный адрес фотографии")
            if (label, url) not in self.checked:
                image = (await self.http.get(url)).raise_for_status().content
                if hashlib.sha256(image).hexdigest() != self.expected[label]:
                    raise Violation("Изменились байты опубликованного фото")
                self.checked.add((label, url))

    async def effects(self):
        rules = await self.api("/faults")
        state = await self.api("/state")
        return {
            "posts": sorted(body["text"] for body in await self.history()),
            "events": state["events"],
            "marker": state["marker"],
            "faults": {
                r["id"]: {"matched": r["matched"], "triggered": r["triggered"]}
                for r in rules
            },
        }
