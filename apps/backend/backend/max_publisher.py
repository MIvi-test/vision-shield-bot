"""Conservative MAX image publisher; URL and upload token stay in memory."""

import asyncio
import json
from datetime import UTC, datetime

import aiohttp
from maxapi.enums import UploadType
from maxapi.methods.types.sended_message import SendedMessage
from maxapi.types import AttachmentUpload
from maxapi.types.attachments.upload import AttachmentPayload
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from backend.database import InboxEvent, PublicationOperation, Submission
from backend.fetcher import attachment_connector, checked_attachment_url
from backend.max_endpoints import MockOrigin
from backend.preview import read_preview
from backend.publication import AttachmentNotReady, PublicationAttempt


def pending_publications(engine, *, source_id: str, bot_id: int, limit: int = 100):
    with Session(engine) as session:
        return list(
            session.scalars(
                select(PublicationOperation.id)
                .join(Submission, Submission.id == PublicationOperation.submission_id)
                .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
                .where(
                    PublicationOperation.state == "pending",
                    or_(
                        PublicationOperation.next_attempt_at.is_(None),
                        PublicationOperation.next_attempt_at <= datetime.now(UTC),
                    ),
                    InboxEvent.source_id == source_id,
                    InboxEvent.bot_id == bot_id,
                )
                .order_by(PublicationOperation.created_at, PublicationOperation.id)
                .limit(limit)
            )
        )


async def upload_image(
    url: str,
    data: bytes,
    *,
    allowed_hosts: frozenset[str],
    emulator_origin: MockOrigin | None = None,
) -> str:
    checked_attachment_url(url, allowed_hosts, emulator_origin)
    connector = attachment_connector(emulator_origin)
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with (
            asyncio.timeout(30),
            connector,
            aiohttp.ClientSession(
                connector=connector, timeout=timeout, trust_env=False
            ) as client,
        ):
            form = aiohttp.FormData()
            form.add_field(
                "data", data, filename="image.jpg", content_type="image/jpeg"
            )
            async with client.post(url, data=form, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError("Upload not confirmed")
                raw = bytearray()
                while chunk := await response.content.read(65537 - len(raw)):
                    raw.extend(chunk)
                    if len(raw) > 65536:
                        raise ValueError("Invalid upload response")
                value = json.loads(raw)
                photos = value.get("photos") if isinstance(value, dict) else None
                if not isinstance(photos, dict) or len(photos) != 1:
                    raise ValueError("Invalid upload response")
                photo = next(iter(photos.values()))
                token = photo.get("token") if isinstance(photo, dict) else None
                if not isinstance(token, str) or not 1 <= len(token) <= 8192:
                    raise ValueError("Invalid upload response")
                return token
    except Exception:
        raise ValueError("MAX image upload failed") from None


class MaxPublisher:
    def __init__(
        self,
        bot,
        client,
        *,
        chat_id: int,
        upload_hosts: frozenset[str],
        emulator_origin: MockOrigin | None = None,
    ):
        self.bot = bot
        self.client = client
        self.chat_id = chat_id
        self.upload_hosts = upload_hosts
        self.emulator_origin = emulator_origin

    async def prepare(self, attempt: PublicationAttempt) -> AttachmentUpload:
        image = await asyncio.to_thread(
            read_preview,
            self.client,
            key=attempt.sanitized_key,
            expected_sha256=attempt.sanitized_sha256,
            expected_size=attempt.sanitized_size,
        )
        upload = await self.bot.get_upload_url(UploadType.IMAGE)
        token = await upload_image(
            upload.url,
            image,
            allowed_hosts=self.upload_hosts,
            emulator_origin=self.emulator_origin,
        )
        attachment = AttachmentUpload(
            type=UploadType.IMAGE, payload=AttachmentPayload(token=token)
        )
        return attachment

    async def send_prepared(self, attachment: AttachmentUpload) -> str:
        # SendMessage hides attachment.not.ready even with SDK retries disabled.
        session = await self.bot.ensure_session()
        async with session.post(
            f"{self.bot.api_url}/messages",
            params={**self.bot.params, "chat_id": self.chat_id},
            json={"attachments": [attachment.model_dump(mode="json")]},
            allow_redirects=False,
        ) as response:
            if response.status != 400 and not 200 <= response.status < 300:
                raise ValueError("MAX did not confirm the post")
            raw = await response.json(content_type=None)
            if response.status == 400:
                if isinstance(raw, dict) and raw.get("code") == "attachment.not.ready":
                    raise AttachmentNotReady
                raise ValueError("MAX did not confirm the post")
            result = SendedMessage.model_validate(raw)
        if result.message.body is None:
            raise ValueError("MAX did not confirm the post")
        return result.message.body.mid

    async def send(self, attempt: PublicationAttempt) -> str:
        return await self.send_prepared(await self.prepare(attempt))
