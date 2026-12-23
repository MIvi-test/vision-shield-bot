import asyncio
import secrets
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from max_emulator import create_app

BOT_TOKEN = secrets.token_urlsafe(24)
MANAGEMENT_TOKEN = secrets.token_urlsafe(24)
BOT_HEADERS = {"Authorization": BOT_TOKEN}
MANAGEMENT_HEADERS = {"X-Emulator-Token": MANAGEMENT_TOKEN}
PHOTO_PATH = Path(__file__).parents[1] / "apps/max-emulator/assets/seedling.png"


async def add_user(
    client: httpx.AsyncClient, user_id: int = 2001, *, headers=MANAGEMENT_HEADERS
) -> None:
    response = await client.post(
        "/__test__/users", headers=headers, json={"user_id": user_id}
    )
    response.raise_for_status()


async def upload_fixture(
    client: httpx.AsyncClient, *, headers=MANAGEMENT_HEADERS
) -> int:
    response = await client.post(
        "/__test__/files",
        params={"name": PHOTO_PATH.name},
        headers={**headers, "Content-Type": "image/png"},
        content=PHOTO_PATH.read_bytes(),
    )
    return response.raise_for_status().json()["file_id"]


async def send_events(
    client: httpx.AsyncClient, *events: dict, headers=MANAGEMENT_HEADERS
) -> list[dict]:
    result = await client.post(
        "/__test__/events", headers=headers, json={"events": events}
    )
    return result.raise_for_status().json()["events"]


@asynccontextmanager
async def live_emulator(management_token: str = MANAGEMENT_TOKEN, witness_origin=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(
                    token=BOT_TOKEN,
                    management_token=management_token,
                    public_origin=origin,
                    witness_origin=witness_origin,
                ),
                log_level="error",
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield origin
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 5)
