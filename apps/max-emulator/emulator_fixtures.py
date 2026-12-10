"""Disk-backed synthetic files and controlled HTTP download responses."""

import asyncio
import re
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from emulator_models import InputModel, MaxError, ObjectID
from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import Field, model_validator
from starlette.requests import ClientDisconnect
from starlette.types import Receive, Scope, Send

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_FILES = 128
MAX_TRANSFERS = 8
# Separate the photo IDs from the v0 message sequence and the SDK upload IDs.
FIRST_FIXTURE_ID = 2**31
MIME_PATTERN = r"^[A-Za-z0-9!#$&^_.+-]{1,63}/[A-Za-z0-9!#$&^_.+-]{1,63}$"
MimeType = Annotated[str, Field(pattern=MIME_PATTERN)]
Characteristic = Annotated[str, Field(min_length=1, max_length=64)]


class DownloadProfile(InputModel):
    status: Literal[200, 403, 404, 410, 429, 500, 502, 503, 504] = 200
    available: bool = True
    ttl_ms: int | None = Field(default=None, ge=1, le=3_600_000)
    mime: MimeType | None = None
    chunk_bytes: int = Field(default=64 * 1024, ge=1, le=256 * 1024)
    interval_ms: int = Field(default=0, ge=0, le=30_000)
    abort_after_bytes: int | None = Field(default=None, ge=0, le=MAX_FILE_BYTES)
    omit_content_length: bool = False
    redirect: ObjectID | Literal["witness"] | None = None

    @model_validator(mode="after")
    def check_redirect(self):
        if self.redirect is not None and (
            self.status != 200 or self.abort_after_bytes is not None
        ):
            raise ValueError("A redirect cannot also return an error status or abort")
        return self


def detect_format(prefix: bytes) -> str | None:
    if prefix[8:12] == b"WEBP" and prefix.startswith(b"RIFF"):
        return "webp"
    for signature, name in (
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"\xff\xd8\xff", "jpeg"),
        (b"GIF87a", "gif"),
        (b"GIF89a", "gif"),
        (b"BM", "bmp"),
        (b"II*\x00", "tiff"),
        (b"MM\x00*", "tiff"),
    ):
        if prefix.startswith(signature):
            return name
    if re.match(rb"\s*(?:<\?xml[^>]*\?>\s*)?<svg[\s>]", prefix):
        return "svg"
    return None


@dataclass
class FixtureFile:
    id: int
    path: Path
    name: str
    size: int
    digest: str
    mime: str
    format: str | None
    characteristics: tuple[str, ...]
    profile: DownloadProfile = field(default_factory=DownloadProfile)
    expires: float | None = None

    def url(self, origin: str) -> str:
        return f"{origin}/fixture-media/{self.path.name}"

    def describe(self, origin: str) -> dict:
        return {
            "file_id": self.id,
            "name": self.name,
            "size": self.size,
            "sha256": self.digest,
            "declared_mime": self.mime,
            "actual_format": self.format,
            "characteristics": self.characteristics,
            "url": self.url(origin),
            "profile": self.profile.model_dump(),
        }

    def attachment(self, origin: str, kind: Literal["image", "file"]) -> dict:
        payload: dict[str, int | str] = {
            "url": self.url(origin),
            "token": f"mock-fixture-{self.id}",
        }
        if kind == "image":
            payload["photo_id"] = self.id
            return {"type": kind, "payload": payload}
        payload["fileId"] = self.id
        return {
            "type": kind,
            "payload": payload,
            "filename": self.name,
            "size": self.size,
        }


class FixtureCatalog:
    """Accounting changes have no await and run on the application's event loop."""

    def __init__(self, clock: Callable[[], float], witness_origin: str | None) -> None:
        self.clock = clock
        self.witness_origin = witness_origin
        self.directory: TemporaryDirectory | None = None
        self.files: dict[int, FixtureFile] = {}
        self.by_key: dict[str, FixtureFile] = {}
        self.active = 0
        self.writing = 0
        self.bytes_used = 0

    def close(self) -> None:
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None

    def _begin_transfer(self) -> None:
        if self.active >= MAX_TRANSFERS:
            raise MaxError(429, "emulator.capacity", "File transfer capacity exhausted")
        self.active += 1

    async def register(
        self, request: Request, name: str, characteristics: list[str]
    ) -> FixtureFile:
        mime = request.headers.get("content-type", "application/octet-stream").lower()
        if not re.fullmatch(MIME_PATTERN, mime):
            raise MaxError(422, "file.mime", "Expected a MIME type without parameters")
        if len(self.files) + self.writing >= MAX_FILES:
            raise MaxError(429, "emulator.capacity", "File count capacity exhausted")
        self._begin_transfer()
        self.writing += 1
        path = None
        size = 0
        created = False
        complete = False
        digest = sha256()
        prefix = bytearray()
        try:
            if self.directory is None:
                self.directory = TemporaryDirectory(prefix="max-fixtures-")
            path = Path(self.directory.name) / token_hex(16)
            async with asyncio.timeout(15):
                with path.open("xb") as target:
                    created = True
                    async for chunk in request.stream():
                        if size + len(chunk) > MAX_FILE_BYTES:
                            raise MaxError(
                                413, "file.too.large", "Fixture exceeds size limit"
                            )
                        if self.bytes_used + len(chunk) > MAX_TOTAL_BYTES:
                            raise MaxError(
                                507, "file.capacity", "Fixture byte quota exhausted"
                            )
                        size += len(chunk)
                        self.bytes_used += len(chunk)
                        digest.update(chunk)
                        prefix.extend(chunk[: 512 - len(prefix)])
                        await run_in_threadpool(target.write, chunk)
            file = FixtureFile(
                FIRST_FIXTURE_ID + len(self.files),
                path,
                name,
                size,
                digest.hexdigest(),
                mime,
                detect_format(bytes(prefix)),
                tuple(characteristics),
            )
            self.files[file.id] = file
            self.by_key[path.name] = file
            complete = True
            return file
        except TimeoutError as exc:
            raise MaxError(
                408, "file.timeout", "Fixture registration timed out"
            ) from exc
        except ClientDisconnect as exc:
            raise MaxError(
                400, "file.incomplete", "Fixture registration was interrupted"
            ) from exc
        except OSError as exc:
            raise MaxError(507, "file.capacity", "Fixture storage unavailable") from exc
        finally:
            self.active -= 1
            self.writing -= 1
            if not complete:
                self.bytes_used -= size
                if path is not None and created:
                    path.unlink(missing_ok=True)

    def get(self, file_id: int) -> FixtureFile:
        file = self.files.get(file_id)
        if file is None:
            raise MaxError(404, "file.not.found", "Unknown fixture file")
        return file

    def configure(self, file_id: int, profile: DownloadProfile) -> FixtureFile:
        file = self.get(file_id)
        if (
            profile.abort_after_bytes is not None
            and profile.abort_after_bytes >= file.size
        ):
            raise MaxError(
                422, "file.profile", "Abort must precede the end of the file"
            )
        if profile.redirect == "witness" and self.witness_origin is None:
            raise MaxError(422, "file.profile", "Witness origin is not configured")
        if isinstance(profile.redirect, int):
            self.get(profile.redirect)
        file.profile = profile
        file.expires = (
            None if profile.ttl_ms is None else self.clock() + profile.ttl_ms / 1000
        )
        return file

    def download(self, key: str, origin: str) -> StreamingResponse | RedirectResponse:
        file = self.by_key.get(key)
        if file is None or not file.profile.available:
            raise MaxError(404, "file.not.found", "Fixture unavailable")
        if file.expires is not None and file.expires <= self.clock():
            raise MaxError(410, "file.expired", "Fixture download URL expired")
        profile = file.profile
        if profile.status != 200:
            raise MaxError(
                profile.status, "file.profile", "Configured fixture response"
            )
        if isinstance(profile.redirect, int):
            return RedirectResponse(
                self.get(profile.redirect).url(origin), status_code=302
            )
        if profile.redirect == "witness":
            assert self.witness_origin is not None
            return RedirectResponse(f"{self.witness_origin}/witness", status_code=302)
        headers = {
            "Content-Disposition": "attachment",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        }
        if not profile.omit_content_length:
            headers["Content-Length"] = str(file.size)
        return FixtureDownload(self, file, profile, headers)


class FixtureDownload(StreamingResponse):
    def __init__(
        self,
        catalog: FixtureCatalog,
        file: FixtureFile,
        profile: DownloadProfile,
        headers: dict[str, str],
    ) -> None:
        self.catalog = catalog
        self.file = file
        self.profile = profile
        self.chunks = self._chunks()
        super().__init__(
            self.chunks,
            headers=headers,
            media_type=profile.mime or file.mime,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.catalog._begin_transfer()
        try:
            try:
                async with asyncio.timeout(120):
                    await super().__call__(scope, receive, send)
            finally:
                await self.chunks.aclose()
        finally:
            self.catalog.active -= 1

    async def _chunks(self) -> AsyncGenerator[bytes]:
        abort_at = self.profile.abort_after_bytes
        remaining = self.file.size if abort_at is None else abort_at
        with self.file.path.open("rb") as source:
            while remaining:
                chunk = await run_in_threadpool(
                    source.read, min(remaining, self.profile.chunk_bytes)
                )
                if not chunk:
                    raise OSError("Fixture ended before its recorded size")
                remaining -= len(chunk)
                yield chunk
                if remaining and self.profile.interval_ms:
                    await asyncio.sleep(self.profile.interval_ms / 1000)
        if abort_at is not None:
            raise ConnectionError("Configured fixture download interruption")
