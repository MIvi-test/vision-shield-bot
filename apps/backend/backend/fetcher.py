"""Bounded download from explicitly allowed public attachment hosts."""

import asyncio
import hashlib
import ipaddress
import os
import socket
from dataclasses import dataclass
from typing import BinaryIO
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import aiohttp
from aiohttp.abc import AbstractResolver
from maxapi.enums import ChatType
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import InboxEvent, Submission
from backend.max_endpoints import MockOrigin, configured_mock_origin


class FetchError(Exception):
    """Classified error without the URL, headers or response body."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
        self.permanent = code in {
            "SOURCE_NOT_ALLOWED",
            "FILE_TOO_LARGE",
            "ATTACHMENT_INVALID",
            "ATTACHMENT_NOT_FOUND",
        }


@dataclass(frozen=True)
class DownloadedFile:
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class MessageSource:
    message_id: str
    chat_id: int
    sender_id: int


def consented_message_source(
    engine, *, submission_id: UUID, source_id: str, bot_id: int
) -> MessageSource:
    """Find a photo source only after consent, for this configured bot."""
    with Session(engine) as session:
        event = session.execute(
            select(InboxEvent)
            .join(Submission, Submission.source_inbox_event_id == InboxEvent.id)
            .where(
                Submission.id == submission_id,
                Submission.status == "validating",
                Submission.consent_id.is_not(None),
                InboxEvent.source_id == source_id,
                InboxEvent.bot_id == bot_id,
                InboxEvent.has_photo.is_(True),
            )
        ).scalar_one_or_none()
        if event is None or event.chat_id is None or event.sender_id is None:
            raise FetchError("SOURCE_NOT_ELIGIBLE")
        return MessageSource(event.message_id, event.chat_id, event.sender_id)


async def resolve_message_attachment(
    bot,
    engine,
    *,
    submission_id: UUID,
    source_id: str,
    bot_id: int,
    allowed_hosts: frozenset[str],
    emulator_origin: MockOrigin | None = None,
) -> str:
    """Check consent, then obtain a short-lived URL without persisting it."""
    source = await asyncio.to_thread(
        consented_message_source,
        engine,
        submission_id=submission_id,
        source_id=source_id,
        bot_id=bot_id,
    )
    try:
        message = await bot.get_message(source.message_id)
    except Exception:
        raise FetchError("ATTACHMENT_UNAVAILABLE") from None
    if (
        message.body is None
        or message.body.mid != source.message_id
        or message.sender is None
        or message.sender.is_bot
        or message.sender.user_id != source.sender_id
        or message.recipient.chat_type != ChatType.DIALOG
        or message.recipient.chat_id != source.chat_id
    ):
        raise FetchError("ATTACHMENT_UNAVAILABLE")
    attachments = [
        item
        for item in message.body.attachments or []
        if item.type in {"image", "file"}
    ]
    if len(attachments) != 1 or attachments[0].payload is None:
        raise FetchError("ATTACHMENT_UNAVAILABLE")
    url = getattr(attachments[0].payload, "url", None)
    if not isinstance(url, str):
        raise FetchError("ATTACHMENT_UNAVAILABLE")
    return checked_attachment_url(url, allowed_hosts, emulator_origin)


def checked_url(url: str, allowed_hosts: frozenset[str]) -> str:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        port = parsed.port
        if (
            parsed.scheme != "https"
            or not host
            or host.lower() not in allowed_hosts
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or port not in (None, 443)
            or any(ord(char) < 33 or ord(char) == 127 for char in url)
        ):
            raise ValueError
        # Literal IPs never qualify, even if accidentally configured as hosts.
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return url
        raise ValueError
    except ValueError:
        raise FetchError("SOURCE_NOT_ALLOWED") from None


def checked_attachment_url(
    url: str, allowed_hosts: frozenset[str], emulator_origin: MockOrigin | None = None
) -> str:
    if emulator_origin is None:
        return checked_url(url, allowed_hosts)
    try:
        return emulator_origin.check(url)
    except ValueError:
        raise FetchError("SOURCE_NOT_ALLOWED") from None


def attachment_connector(emulator_origin: MockOrigin | None = None):
    if emulator_origin is not None:
        emulator_origin.require_mock()
    return aiohttp.TCPConnector(
        resolver=None if emulator_origin is not None else PublicResolver(),
        use_dns_cache=False,
    )


def configured_attachment_access(
    host_setting: str,
) -> tuple[frozenset[str], MockOrigin | None]:
    emulator_origin = configured_mock_origin()
    if emulator_origin is not None:
        return frozenset(), emulator_origin
    hosts = frozenset(
        host.strip().lower()
        for host in os.getenv(host_setting, "").split(",")
        if host.strip()
    )
    if not hosts:
        raise ValueError(f"Set {host_setting} for real MAX")
    for host in hosts:
        checked_url(f"https://{host}/", hosts)
    return hosts, None


class PublicResolver(AbstractResolver):
    """Resolve once for the connector and reject any non-public result."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM, family=family
        )
        resolved = []
        for resolved_family, _, protocol, _, address in records:
            ip = ipaddress.ip_address(address[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise FetchError("SOURCE_NOT_ALLOWED")
            resolved.append(
                {
                    "hostname": host,
                    "host": str(ip),
                    "port": address[1],
                    "family": resolved_family,
                    "proto": protocol,
                    "flags": socket.AI_NUMERICHOST,
                }
            )
        if not resolved:
            raise FetchError("ATTACHMENT_UNAVAILABLE")
        return resolved

    async def close(self):
        pass


async def download_attachment(
    url: str,
    destination: BinaryIO,
    *,
    allowed_hosts: frozenset[str],
    emulator_origin: MockOrigin | None = None,
    max_bytes: int = 10 * 1024 * 1024,
    timeout_seconds: float = 30,
    max_redirects: int = 3,
) -> DownloadedFile:
    """Write bytes to caller-owned temporary storage; caller removes on error."""
    if max_bytes <= 0 or timeout_seconds <= 0 or not 0 <= max_redirects <= 5:
        raise ValueError("Invalid download limits")
    checked_attachment_url(url, allowed_hosts, emulator_origin)
    connector = attachment_connector(emulator_origin)
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    try:
        async with (
            asyncio.timeout(timeout_seconds),
            connector,
            aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                trust_env=False,
                auto_decompress=False,
            ) as client,
        ):
            for attempt in range(max_redirects + 1):
                checked_attachment_url(url, allowed_hosts, emulator_origin)
                async with client.get(
                    url, allow_redirects=False, headers={"Accept-Encoding": "identity"}
                ) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location or attempt == max_redirects:
                            raise FetchError("ATTACHMENT_UNAVAILABLE")
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        if response.status == 413:
                            raise FetchError("FILE_TOO_LARGE")
                        if response.status in {404, 410}:
                            raise FetchError("ATTACHMENT_NOT_FOUND")
                        if response.status in {400, 415}:
                            raise FetchError("ATTACHMENT_INVALID")
                        raise FetchError("ATTACHMENT_UNAVAILABLE")
                    if (
                        response.headers.get("Content-Encoding", "identity").lower()
                        != "identity"
                    ):
                        raise FetchError("ATTACHMENT_UNAVAILABLE")
                    if (
                        response.content_length is not None
                        and response.content_length > max_bytes
                    ):
                        raise FetchError("FILE_TOO_LARGE")
                    digest, size = hashlib.sha256(), 0
                    async for chunk in response.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > max_bytes:
                            raise FetchError("FILE_TOO_LARGE")
                        digest.update(chunk)
                        destination.write(chunk)
                    if size == 0:
                        raise FetchError("ATTACHMENT_UNAVAILABLE")
                    return DownloadedFile(size, digest.hexdigest())
    except FetchError:
        raise
    except aiohttp.ClientError, OSError, TimeoutError:
        raise FetchError("ATTACHMENT_UNAVAILABLE") from None
    raise FetchError("ATTACHMENT_UNAVAILABLE")


async def download_submission_attachment(
    bot,
    engine,
    destination: BinaryIO,
    *,
    submission_id: UUID,
    source_id: str,
    bot_id: int,
    allowed_hosts: frozenset[str],
    emulator_origin: MockOrigin | None = None,
    max_bytes: int = 10 * 1024 * 1024,
    timeout_seconds: float = 30,
) -> DownloadedFile:
    """Resolve only an eligible submission and stream its verified source."""
    url = await resolve_message_attachment(
        bot,
        engine,
        submission_id=submission_id,
        source_id=source_id,
        bot_id=bot_id,
        allowed_hosts=allowed_hosts,
        emulator_origin=emulator_origin,
    )
    return await download_attachment(
        url,
        destination,
        allowed_hosts=allowed_hosts,
        emulator_origin=emulator_origin,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
    )
