"""Only the server created for this invocation receives requests."""

import asyncio
from pathlib import Path

from infra.local_max import local_server

from .engine import run
from .plan import Arrival, Config

PHOTO = Path(__file__).resolve().parents[2] / "apps/max-emulator/assets/seedling.png"


async def execute(cfg: Config):
    photo = await asyncio.to_thread(PHOTO.read_bytes)
    async with local_server() as (http, _, control):
        http.headers["X-Emulator-Token"] = control

        async def post(path, **kwargs):
            response = await http.post("/__test__/" + path, **kwargs)
            return response.raise_for_status().json()

        async with asyncio.timeout(15):
            for user in range(2001, 2001 + cfg.users):
                await post("users", json={"user_id": user})
            files = []
            for name, data in (
                ("seedling.png", photo),
                ("broken.png", b"invalid image"),
            ):
                entry = await post("files", params={"name": name}, content=data)
                files.append(entry["file_id"])

        async def send(event: Arrival, event_id: int | None) -> int:
            if event_id is not None:
                reply = await post(f"events/{event_id}/replay")
                if reply["event_id"] != event_id:
                    raise ValueError("Unexpected replay ID")
                return event_id
            body = {
                "type": "message_created",
                "user_id": event.user,
                "text": "workload",
                "file_id": files[int(event.invalid)],
            }
            response = await post("events", json={"events": [body]})
            identifier = response["events"][0]["event_id"]
            if type(identifier) is not int or identifier < 1:
                raise ValueError("Invalid event ID")
            return identifier

        result = await run(cfg, send)
        state = (await http.get("/__test__/state")).raise_for_status().json()
        result["observed"] = {"events": state["events"], "deliveries": state["marker"]}
        return result
