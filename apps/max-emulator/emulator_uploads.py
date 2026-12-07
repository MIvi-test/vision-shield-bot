"""Bounded multipart intake and the test model of a MAX image upload."""

import asyncio
import secrets
from dataclasses import dataclass
from time import monotonic

from emulator_models import MaxError, UploadConfiguration
from python_multipart.multipart import parse_options_header
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import Request

MAX_FILE_BYTES = 10 * 1024**2
MAX_BODY_BYTES = MAX_FILE_BYTES + 16 * 1024
MAX_STORED_BYTES = 32 * 1024**2
MAX_UPLOADS = 128
MAX_ACTIVE_UPLOADS = 2
# Legacy incoming photos use the small message sequence as photo_id.
FIRST_UPLOAD_ID = 2**32
IMAGE_MEDIA_TYPES = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "image/bmp",
        "image/tiff",
        "image/heic",
    }
)


@dataclass(frozen=True)
class ImageFile:
    content: bytes
    media_type: str


@dataclass
class Upload:
    id: int
    expires_at: float
    ready_delay: float
    remaining_attempts: int
    status: str = "created"
    ready_at: float = 0
    file_key: str | None = None
    size: int = 0

    def refresh(self, now: float) -> None:
        if self.status not in {"failed", "expired"} and now >= self.expires_at:
            self.status = "expired"
        elif (
            self.status == "processing"
            and not self.remaining_attempts
            and now >= self.ready_at
        ):
            self.status = "ready"

    def summary(self) -> dict:
        self.refresh(monotonic())
        return {
            "id": self.id,
            "status": self.status,
            "remaining_attempts": self.remaining_attempts,
            "size": self.size,
        }


class UploadStore:
    """Mutations run synchronously under the emulator's state lock."""

    def __init__(self) -> None:
        self.configuration = UploadConfiguration()
        self.slots: dict[str, Upload] = {}
        self.tokens: dict[str, Upload] = {}
        self.files: dict[str, ImageFile] = {}
        self.receiving: set[str] = set()
        self.bytes_stored = 0

    def create(self) -> str:
        if len(self.slots) >= MAX_UPLOADS:
            raise MaxError(429, "emulator.capacity", "Upload slots exhausted")
        key = secrets.token_urlsafe(24)
        config = self.configuration
        self.slots[key] = Upload(
            id=FIRST_UPLOAD_ID + len(self.slots),
            expires_at=monotonic() + config.ttl_ms / 1000,
            ready_delay=config.ready_delay_ms / 1000,
            remaining_attempts=config.ready_after_attempts,
        )
        return key

    def _open_slot(self, key: str) -> Upload:
        slot = self.slots.get(key)
        if slot is None:
            raise MaxError(404, "upload.not.found", "Unknown upload URL")
        slot.refresh(monotonic())
        if slot.status == "expired":
            raise MaxError(410, "upload.expired", "Upload URL expired")
        if slot.status != "created":
            raise MaxError(
                409, "upload.unavailable", "Upload URL already used or disabled"
            )
        return slot

    def reserve(self, key: str) -> None:
        self._open_slot(key)
        if key in self.receiving:
            raise MaxError(409, "upload.busy", "Upload is already in progress")
        if len(self.receiving) >= MAX_ACTIVE_UPLOADS:
            raise MaxError(429, "emulator.capacity", "Too many active uploads")
        self.receiving.add(key)

    def complete(self, key: str, file: ImageFile) -> dict:
        slot = self._open_slot(key)
        if self.bytes_stored + len(file.content) > MAX_STORED_BYTES:
            raise MaxError(429, "emulator.capacity", "Upload storage exhausted")
        file_key = secrets.token_urlsafe(24)
        token = secrets.token_urlsafe(24)
        now = monotonic()
        slot.file_key = file_key
        slot.size = len(file.content)
        slot.ready_at = now + slot.ready_delay
        slot.status = "processing"
        slot.refresh(now)
        self.files[file_key] = file
        self.tokens[token] = slot
        self.bytes_stored += slot.size
        return {"photos": {str(slot.id): {"token": token}}}

    def resolve(self, tokens: list[str], origin: str) -> dict[str, dict]:
        now = monotonic()
        photos = {}
        waiting: list[Upload] = []
        for token in dict.fromkeys(tokens):
            slot = self.tokens.get(token)
            if slot is None:
                raise MaxError(400, "attachment.invalid", "Unknown image token")
            slot.refresh(now)
            if slot.status == "expired":
                raise MaxError(400, "attachment.expired", "Image token expired")
            if slot.status == "failed":
                raise MaxError(400, "attachment.invalid", "Image processing failed")
            if slot.status == "processing":
                waiting.append(slot)
            photos[token] = {
                "type": "image",
                "payload": {
                    "photo_id": slot.id,
                    "token": token,
                    "url": f"{origin}/uploaded-media/{slot.file_key}",
                },
            }
        if waiting:
            for slot in waiting:
                if slot.remaining_attempts:
                    slot.remaining_attempts -= 1
            raise MaxError(400, "attachment.not.ready", "Image is still processing")
        return photos

    def stop(self, upload_id: int, status: str) -> dict:
        for slot in self.slots.values():
            if slot.id == upload_id:
                slot.status = status
                return slot.summary()
        raise MaxError(404, "upload.not.found", "Unknown upload ID")


class ImageMultipartParser(MultiPartParser):
    def __init__(self, request: Request):
        super().__init__(
            request.headers, bounded_body(request), max_files=1, max_fields=0
        )
        self.complete = False

    def on_end(self) -> None:
        self.complete = True


async def bounded_body(request: Request):
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > MAX_BODY_BYTES:
            raise MaxError(413, "upload.too.large", "Multipart body is too large")
        yield chunk


async def read_image(request: Request) -> ImageFile:
    content_type, options = parse_options_header(request.headers.get("content-type"))
    if (
        content_type != b"multipart/form-data"
        or not 1 <= len(options.get(b"boundary", b"")) <= 70
    ):
        raise MaxError(400, "upload.invalid", "Expected a multipart image")
    parser = ImageMultipartParser(request)
    try:
        async with asyncio.timeout(10):
            form = await parser.parse()
            try:
                # The SDK uses 'data'. Accept the standard single 'file' alias for test clients.
                field = form.get("data") or form.get("file")
                if (
                    not parser.complete
                    or not isinstance(field, UploadFile)
                    or not field.size
                ):
                    raise MaxError(
                        400, "upload.invalid", "Expected one complete, nonempty image"
                    )
                if field.size > MAX_FILE_BYTES:
                    raise MaxError(
                        413, "upload.too.large", "Image exceeds the emulator limit"
                    )
                content = await field.read()
                media_type = field.content_type or ""
            finally:
                await form.close()
    except MultiPartException as exc:
        raise MaxError(400, "upload.invalid", "Malformed multipart image") from exc
    except TimeoutError as exc:
        raise MaxError(
            408, "upload.timeout", "Image upload did not finish in time"
        ) from exc
    if media_type not in IMAGE_MEDIA_TYPES:
        media_type = "application/octet-stream"
    return ImageFile(content, media_type)
