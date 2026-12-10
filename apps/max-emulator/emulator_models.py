"""Input models for the supported MAX and test-control operations."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

BOT_ID = 1001
Permission = Literal[
    "edit",
    "pin_message",
    "write",
    "add_remove_members",
    "change_chat_info",
    "delete",
    "read_all_messages",
]
PERMISSIONS: tuple[Permission, ...] = (
    "edit",
    "pin_message",
    "write",
    "add_remove_members",
    "change_chat_info",
    "delete",
    "read_all_messages",
)
UserID = Annotated[int, Field(gt=BOT_ID, le=2**63 - 1)]
ChannelID = Annotated[int, Field(ge=-(2**63), lt=0)]
ShortID = Annotated[str, Field(min_length=1, max_length=128)]
ObjectID = Annotated[int, Field(ge=1, le=2**63 - 1)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IncomingMessage(InputModel):
    user_id: UserID = 2001
    text: str = Field(default="", max_length=4000)
    photo: bool = False

    @model_validator(mode="after")
    def require_content(self):
        if not self.text and not self.photo:
            raise ValueError("Provide text or photo=true")
        return self


class ImageToken(InputModel):
    token: ShortID


class ImageAttachment(InputModel):
    type: Literal["image"]
    payload: ImageToken


class CallbackButton(InputModel):
    type: Literal["callback"]
    text: str = Field(min_length=1, max_length=128)
    payload: str = Field(min_length=1, max_length=1024)
    intent: Literal["default", "positive", "negative"] | None = None


class KeyboardPayload(InputModel):
    buttons: list[
        Annotated[list[CallbackButton], Field(min_length=1, max_length=7)]
    ] = Field(min_length=1, max_length=30)


class KeyboardAttachment(InputModel):
    type: Literal["inline_keyboard"]
    payload: KeyboardPayload


Attachment = Annotated[
    ImageAttachment | KeyboardAttachment, Field(discriminator="type")
]


class OutgoingMessage(InputModel):
    text: str | None = Field(default=None, max_length=3999)
    attachments: list[Attachment] | None = Field(default=None, max_length=10)
    notify: bool | None = True
    format: Literal["markdown", "html"] | None = None

    @model_validator(mode="after")
    def require_content(self):
        keyboards = [
            item
            for item in self.attachments or []
            if isinstance(item, KeyboardAttachment)
        ]
        if sum(len(row) for item in keyboards for row in item.payload.buttons) > 20:
            raise ValueError("Provide at most 20 callback buttons per message")
        if not self.text and not any(
            isinstance(attachment, ImageAttachment)
            for attachment in self.attachments or []
        ):
            raise ValueError("Provide text or an image attachment")
        return self


class TestUser(InputModel):
    user_id: UserID


class ChannelPermissions(InputModel):
    is_admin: bool = True
    permissions: set[Permission] = Field(default_factory=lambda: set(PERMISSIONS))


class TestChannel(ChannelPermissions):
    chat_id: ChannelID
    title: str = Field(min_length=1, max_length=128)
    type: Literal["channel", "chat"] = "channel"
    owner_id: UserID = 2001


class TestCallback(InputModel):
    message_id: ShortID
    user_id: UserID
    payload: str = Field(min_length=1, max_length=1024)


class DeliveryOptions(InputModel):
    delay_ms: int = Field(default=0, ge=0, le=90_000)
    drop: bool = False

    @model_validator(mode="after")
    def check_drop(self):
        if self.drop and self.delay_ms:
            raise ValueError("A dropped delivery cannot also be delayed")
        return self


class MessageEvent(InputModel):
    type: Literal["message_created"]
    user_id: UserID
    chat_id: ChannelID | None = None
    text: str = Field(default="", max_length=4000)
    file_id: ObjectID | None = None
    attachment_type: Literal["image", "file"] = "image"
    forward_message_id: ShortID | None = None
    delivery: DeliveryOptions = Field(default_factory=DeliveryOptions)

    @model_validator(mode="after")
    def require_content(self):
        if not (self.text or self.file_id or self.forward_message_id):
            raise ValueError("Provide text, a file_id, or a forward_message_id")
        return self


class CallbackEvent(TestCallback):
    type: Literal["message_callback"]
    delivery: DeliveryOptions = Field(default_factory=DeliveryOptions)


EventInput = Annotated[MessageEvent | CallbackEvent, Field(discriminator="type")]


class EventBatch(InputModel):
    events: list[EventInput] = Field(min_length=1, max_length=100)
    order: list[int] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def check_order(self):
        if self.order is not None and sorted(self.order) != list(
            range(len(self.events))
        ):
            raise ValueError("Order must be a permutation of zero-based event indexes")
        return self


class DeliveryRetention(InputModel):
    count: int = Field(default=512, ge=1, le=2048)
    ttl_ms: int | None = Field(default=None, ge=1, le=3_600_000)


class CallbackAnswer(InputModel):
    notification: str | None = Field(default=None, max_length=4000)


class UploadConfiguration(InputModel):
    ready_delay_ms: int = Field(default=0, ge=0, le=60_000)
    ready_after_attempts: int = Field(default=0, ge=0, le=100)
    ttl_ms: int = Field(default=900_000, ge=1, le=3_600_000)

    @model_validator(mode="after")
    def one_readiness_mode(self):
        if self.ready_delay_ms and self.ready_after_attempts:
            raise ValueError("Choose readiness by delay or by attempts")
        return self


class StopUpload(InputModel):
    status: Literal["expired", "failed"]


class MaxError(Exception):
    """Synthetic MAX-style error with a stable SDK-readable code."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
