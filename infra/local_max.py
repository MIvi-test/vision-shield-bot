"""Isolated MAX server for local test tools."""

import asyncio
import secrets
import socket
from contextlib import asynccontextmanager

import httpx
import uvicorn
from max_emulator import create_app


@asynccontextmanager
async def local_server():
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
                yield http, token, control
        finally:
            server.should_exit = True
            try:
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
