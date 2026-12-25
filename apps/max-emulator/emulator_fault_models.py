"""Validated, bounded configuration shared by the control API and YAML."""

from dataclasses import dataclass
from functools import cached_property
from typing import Annotated, Literal, Self

from emulator_fixtures import MAX_FILE_BYTES
from emulator_models import BOT_ID
from emulator_mutations import Mutation
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

QUERY_INT = TypeAdapter(int)
Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")]
Positive = Annotated[int, Field(ge=1, le=2**63 - 1)]
Milliseconds = Annotated[int, Field(ge=1, le=86400000)]
Phase = Literal["before_effect", "after_effect"]


@dataclass(frozen=True)
class Operation:
    method: str
    route: str
    params: tuple[str, ...] = ()
    path_id: str | None = None
    file: bool = False


ROUTES = {
    "get_me": Operation("GET", "/me"),
    "get_subscriptions": Operation("GET", "/subscriptions"),
    "get_updates": Operation(
        "GET", "/updates", ("marker", "timeout", "types", "limit")
    ),
    "send_message": Operation("POST", "/messages", ("chat_id", "user_id")),
    "get_messages": Operation(
        "GET", "/messages", ("chat_id", "message_ids", "count", "from", "to")
    ),
    "get_message": Operation("GET", "/messages/{message_id}", path_id="message_id"),
    "delete_message": Operation("DELETE", "/messages", ("message_id",)),
    "create_upload": Operation("POST", "/uploads", ("type",)),
    "get_chat": Operation("GET", "/chats/{chat_id}", path_id="chat_id"),
    "get_membership": Operation(
        "GET", "/chats/{chat_id}/members/me", path_id="chat_id"
    ),
    "answer_callback": Operation("POST", "/answers", ("callback_id",)),
    "upload_image": Operation("POST", "/uploadImage", path_id="upload_id", file=True),
    "download_image": Operation("GET", "/uploaded-media/{file_key}", file=True),
    "download_fixture": Operation(
        "GET", "/fixture-media/{file_key}", path_id="file_id", file=True
    ),
    "bot_avatar": Operation("GET", "/avatar.png", file=True),
}


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )


class Activation(Model):
    enabled: bool


class Match(Model):
    method: Literal["GET", "POST", "DELETE"] | None = None
    route: str | None = None
    operation: str | None = None
    chat_id: int | None = Field(None, ge=-(2**63), le=2**63 - 1)
    user_id: Positive | None = Field(None, gt=BOT_ID)
    message_id: str | None = Field(None, min_length=1, max_length=128)
    callback_id: str | None = Field(None, min_length=1, max_length=128)
    file_id: Positive | None = None
    upload_id: Positive | None = None
    query: dict[Key, Annotated[str, Field(max_length=256)]] = Field(
        default_factory=dict, max_length=8
    )

    @cached_property
    def operations(self) -> frozenset[str]:
        ids = self.model_dump(
            exclude_none=True, exclude={"method", "route", "operation", "query"}
        ).keys()
        return frozenset(
            op
            for op, spec in ROUTES.items()
            if self.operation in (None, op)
            and self.method in (None, spec.method)
            and self.route in (None, spec.route)
            and self.query.keys() <= set(spec.params)
            and ids <= set(spec.params) | {spec.path_id}
        )

    @model_validator(mode="after")
    def consistent(self) -> Self:
        values = self.model_dump(exclude_none=True, exclude={"query"})
        keys = values.keys() | self.query.keys()
        if {"chat_id", "user_id"} <= keys or {"chat_id", "message_ids"} <= keys:
            raise ValueError("Conflicting recipient or selector")
        for key in values.keys() & self.query.keys():
            actual = values[key]
            if isinstance(actual, int):
                if QUERY_INT.validate_python(self.query[key]) != actual:
                    raise ValueError("Conflicting numeric filter")
            elif self.query[key] != actual:
                raise ValueError("Conflicting filter")
        self.validate_query()
        return self

    def validate_query(self) -> None:
        for name in ("message_id", "callback_id"):
            if name in self.query and not 1 <= len(self.query[name]) <= 128:
                raise ValueError("Invalid ID")
        start = QUERY_INT.validate_python(self.query.get("from", "0"))
        end = QUERY_INT.validate_python(self.query.get("to", str(start)))
        if start < 0 or end < start:
            raise ValueError("Invalid time range")
        if "type" in self.query and self.query["type"] != "image":
            raise ValueError("Unsupported upload type")
        for name, low, high in (
            ("user_id", BOT_ID + 1, 2**63 - 1),
            ("chat_id", -(2**63), 2**63 - 1),
            ("timeout", 0, 90),
            ("limit", 1, 1000),
            ("count", 1, 100),
            ("marker", 0, 2**63 - 1),
        ):
            if (
                name in self.query
                and not low <= QUERY_INT.validate_python(self.query[name]) <= high
            ):
                raise ValueError("Query outside route bounds")


class Delay(Model):
    type: Literal["delay"]
    delay_ms: int = Field(ge=1, le=60000)
    jitter_ms: int = Field(0, ge=0, le=60000)


class Timeout(Model):
    type: Literal["timeout"]
    delay_ms: int = Field(ge=1, le=60000)


class Error(Model):
    type: Literal["http_error"]
    status: int = Field(ge=400, le=599)

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.status == 429:
            raise ValueError("Use rate_limited")
        return self


class Throttle(Model):
    type: Literal["rate_limited"]
    retry_after: int | None = Field(None, ge=1, le=86400)


class Abort(Model):
    type: Literal["stream_abort"]
    after_bytes: int = Field(ge=0, lt=MAX_FILE_BYTES)


class Failure(Model):
    type: Literal[
        "unavailable",
        "access_denied",
        "not_found",
        "attachment_not_ready",
        "disconnect",
    ]


Action = Delay | Timeout | Error | Throttle | Abort | Failure | Mutation


class Rule(Model):
    id: Key
    enabled: bool = False
    priority: int = Field(0, ge=-1000000, le=1000000)
    phase: Phase
    match: Match = Field(default_factory=Match)
    ttl_ms: Milliseconds | None = None
    occurrence: Positive | None = None
    max_triggers: Positive | None = None
    probability: float = Field(1.0, ge=0, le=1)
    action: Action = Field(discriminator="type")

    def counter_key(self) -> tuple[Match, Phase, int | None, int | None, int | None]:
        return (self.match, self.phase, self.occurrence, self.ttl_ms, self.max_triggers)

    @cached_property
    def filters(self) -> dict[str, str | int]:
        return self.match.model_dump(
            exclude_none=True, exclude={"query", "method", "operation", "route"}
        )

    def matches(self, fields: dict[str, int | str], query: dict[str, str]) -> bool:
        return (
            self.filters.items() <= fields.items()
            and self.match.query.items() <= query.items()
        )

    @model_validator(mode="after")
    def compatible(self) -> Self:
        operations = self.match.operations
        if not operations:
            raise ValueError("Impossible predicate")
        if isinstance(self.action, Mutation) and (
            self.phase != "after_effect"
            or len(operations) != 1
            or any(ROUTES[op].file and op != "upload_image" for op in operations)
        ):
            raise ValueError("Mutation requires one JSON operation in after_effect")
        if isinstance(self.action, Abort) and (
            operations != {"download_fixture"} or self.phase != "after_effect"
        ):
            raise ValueError("Abort requires a fixture response")
        if self.action.type == "attachment_not_ready" and (
            operations != {"send_message"} or self.phase != "before_effect"
        ):
            raise ValueError("Attachment readiness precedes publication")
        return self


class Budget(Model):
    id: Key
    enabled: bool = False
    scope: Literal["bot", "recipient"]
    operation: str | None = None
    retry_after: bool = False

    def applies(self, operation: str) -> bool:
        return self.enabled and (
            self.operation == operation
            or (self.operation is None and not ROUTES[operation].file)
        )

    @model_validator(mode="after")
    def valid_scope(self) -> Self:
        if self.operation is not None and self.operation not in ROUTES:
            raise ValueError("Unknown operation")
        if self.scope == "recipient" and self.operation != "send_message":
            raise ValueError("Recipient requires send_message")
        return self


class Window(Budget):
    algorithm: Literal["sliding_window"] = "sliding_window"
    limit: int = Field(ge=1, le=10000)
    window_ms: Milliseconds


class Bucket(Budget):
    algorithm: Literal["token_bucket"]
    operation: str
    capacity: int = Field(ge=1, le=10000)
    refill_per_second: float = Field(ge=0.01, le=10000)


Limits = Annotated[list[Window | Bucket], Field(max_length=16)]


class Profile(Model):
    version: int = Field(1, ge=1, le=1)
    seed: int = Field(0, ge=0, le=2**63 - 1)
    rules: list[Rule] = Field(default_factory=list, max_length=128)
    limits: Limits = Field(default_factory=list)

    @model_validator(mode="after")
    def unique(self) -> Self:
        for items in (self.rules, self.limits):
            if len({item.id for item in items}) != len(items):
                raise ValueError("Duplicate ID")
        return self
