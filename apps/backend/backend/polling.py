"""MAX polling client configuration and non-durable connectivity demo."""

import asyncio
import os
from collections import OrderedDict
from urllib.parse import urlsplit

from maxapi import Bot
from maxapi.client.default import DefaultConnectionProperties
from maxapi.enums import ChatType, UpdateType
from maxapi.types import MessageCreated

from backend.replies import choose_reply


class MockPollingBot:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.replied: OrderedDict[tuple[int, str], None] = OrderedDict()

    async def poll_once(self, marker: int | None, *, timeout: int = 20) -> int | None:
        batch = await self.bot.get_updates(
            marker=marker,
            timeout=timeout,
            types=[UpdateType.MESSAGE_CREATED],
        )
        next_marker = batch.get("marker")
        if next_marker is None and batch["updates"]:
            raise RuntimeError("MAX вернул события без маркера")
        for raw_event in batch["updates"]:
            event = MessageCreated.model_validate(raw_event)
            message = event.message
            if (
                message.recipient.chat_type != ChatType.DIALOG
                or message.recipient.chat_id is None
                or message.sender is None
                or message.sender.is_bot
                or message.body is None
            ):
                continue

            key = (message.recipient.chat_id, message.body.mid)
            if key in self.replied:
                continue

            has_photo = any(
                attachment.type == "image"
                for attachment in message.body.attachments or []
            )
            text = choose_reply(message.body.text or "", has_photo=has_photo)
            result = await self.bot.send_message(
                chat_id=message.recipient.chat_id, text=text
            )
            if result is None:
                raise RuntimeError("SDK не подтвердил отправку ответа")
            self.replied[key] = None
            if len(self.replied) > 1000:
                self.replied.popitem(last=False)

        return next_marker if next_marker is not None else marker


def create_mock_bot() -> Bot:
    if os.getenv("MAX_MODE", "mock") != "mock":
        raise ValueError("Этот процесс поддерживает только MAX_MODE=mock")
    url = os.getenv("MAX_API_BASE_URL", "http://127.0.0.1:8081")
    address = urlsplit(url)
    if (
        address.scheme != "http"
        or address.hostname not in {"localhost", "127.0.0.1", "::1", "max-emulator"}
        or address.username is not None
        or address.password is not None
        or address.path not in {"", "/"}
        or address.query
        or address.fragment
    ):
        raise ValueError("Укажите локальный HTTP-адрес эмулятора без пути")
    token = os.getenv("MAX_EMULATOR_TOKEN")
    if not token:
        raise ValueError("Задайте MAX_EMULATOR_TOKEN")
    bot = Bot(
        token=token,
        auto_requests=False,
        after_upload_attempts=1,
        after_upload_retry_delay=0,
        default_connection=DefaultConnectionProperties(timeout=30, max_retries=0),
    )
    bot.set_api_url(url.rstrip("/"))
    return bot


def create_bot() -> Bot:
    mode = os.getenv("MAX_MODE", "mock")
    if mode == "mock":
        return create_mock_bot()
    if mode != "polling":
        raise ValueError("MAX_MODE: mock или polling")
    token = os.getenv("MAX_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("Для MAX_MODE=polling задайте MAX_BOT_TOKEN")
    # Never send the real credential to a configurable or emulator endpoint.
    bot = Bot(
        token=token,
        auto_requests=False,
        after_upload_attempts=1,
        after_upload_retry_delay=0,
        default_connection=DefaultConnectionProperties(timeout=30, max_retries=0),
    )
    bot.set_api_url("https://platform-api2.max.ru")
    return bot


def source_id() -> str:
    source = os.getenv("MAX_SOURCE_ID", "").strip()
    if os.getenv("MAX_MODE", "mock") == "polling" and (
        not source or source == "mock-local"
    ):
        raise ValueError("Для реального MAX задайте отдельный стабильный MAX_SOURCE_ID")
    return source or "mock-local"


async def run() -> None:
    bot = create_bot()
    try:
        await bot.get_me()
        adapter = MockPollingBot(bot)
        marker = None if os.getenv("MAX_MODE", "mock") == "polling" else 0
        print("Бот подключён к MAX. Остановка: Ctrl+C.", flush=True)
        while True:
            marker = await adapter.poll_once(marker)
            if os.getenv("MAX_MODE", "mock") == "polling":
                await asyncio.sleep(0.5)
    finally:
        await bot.close_session()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("Бот остановлен.")
    except Exception as exc:
        # SDK exceptions can contain response bodies; do not print them.
        print(
            f"Бот остановлен: {type(exc).__name__}. "
            "Проверьте MAX_MODE, подключение и настройки токена. "
            "Перед повторным запуском учтите повторное чтение истории."
        )
        raise SystemExit(1) from None
