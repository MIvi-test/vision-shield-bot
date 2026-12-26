"""Only paths listed here may differ from the recording. * denotes a list item."""

from dataclasses import dataclass, field

RECORDED_SDK = "maxapi 1.2.3"
SDK = "maxapi 1.2.5"


@dataclass(frozen=True)
class Contract:
    fixture: str
    operation: str
    dynamic_fields: dict[str, str] = field(default_factory=dict)
    bindings: dict[str, str] = field(default_factory=dict)
    optional_fields: frozenset[str] = frozenset()


def under(prefix: str, rules: dict[str, str]) -> dict[str, str]:
    return {prefix + path: kind for path, kind in rules.items()}


USER = {
    "/first_name": "nonempty",
    "/name": "nonempty",
    "/username": "nonempty",
    "/last_activity_time": "timestamp",
}
BOT = {
    **USER,
    "/description": "nonempty",
    "/avatar_url": "avatar",
    "/full_avatar_url": "avatar",
}
MESSAGE = {
    "/timestamp": "timestamp",
    "/stat/views": "counter",
    **under("/sender", USER),
    "/body/attachments/*/payload/token": "nonempty",
    "/body/attachments/*/payload/url": "media",
}
MESSAGE_IDS = {
    "/body/mid": "message",
    "/body/seq": "sequence",
    "/recipient/user_id": "user",
    "/recipient/chat_id": "chat",
    "/sender/user_id": "user",
    "/body/attachments/*/payload/photo_id": "photo",
    "/body/attachments/*/payload/fileId": "file",
    "/link/message/mid": "message",
    "/link/message/seq": "sequence",
    "/link/chat_id": "chat",
}


def updates(kind: str) -> Contract:
    # Uploaded images and the catalog of injected files have distinct IDs.
    message_ids = MESSAGE_IDS.copy()
    if kind in {"image", "text-and-image"}:
        message_ids["/body/attachments/*/payload/photo_id"] = "incoming_photo"
    return Contract(
        f"updates-{kind}",
        "get_updates",
        {
            "/marker": "counter",
            "/updates/*/timestamp": "timestamp",
            "/updates/*/user_locale": "locale",
            "/updates/*/callback/timestamp": "timestamp",
            **under("/updates/*/callback/user", USER),
            **under("/updates/*/message", MESSAGE),
        },
        {
            "/updates/*/callback/callback_id": "callback",
            "/updates/*/callback/user/user_id": "user",
            **under("/updates/*/message", message_ids),
        },
        frozenset({"/updates/*/message/sender"}),
    )


CASES = (
    Contract("get-me", "get_me", BOT, {"/user_id": "user"}),
    Contract(
        "get-channel-membership",
        "get_membership",
        {**BOT, "/last_access_time": "timestamp", "/join_time": "timestamp"},
        {"/user_id": "user"},
    ),
    Contract(
        "get-channel",
        "get_chat",
        {"/last_event_time": "timestamp", "/link": "channel"},
        {"/chat_id": "chat", "/owner_id": "user", "/participants": "user_keys"},
    ),
    *(
        updates(k)
        for k in (
            "empty",
            "text",
            "image",
            "file",
            "forward",
            "text-and-image",
            "channel-post",
            "callback",
        )
    ),
    Contract("post-uploads-image", "create_upload", {"/url": "upload"}),
    Contract(
        "upload-image-response",
        "upload_image",
        {"/photos/*/token": "nonempty"},
        {"/photos": "upload_keys"},
    ),
    *(
        Contract(
            name,
            "send_message",
            under("/message", MESSAGE),
            under("/message", MESSAGE_IDS),
            frozenset({"/message/sender"}),
        )
        for name in (
            "post-message-text",
            "post-message-image",
            "post-channel-image-keyboard",
        )
    ),
    *(
        Contract(
            name,
            "get_messages",
            under("/messages/*", MESSAGE),
            under("/messages/*", MESSAGE_IDS),
            frozenset({"/messages/*/sender"}),
        )
        for name in (
            "get-channel-messages",
            "get-message-by-id",
            "get-message-statistics",
            "get-deleted-message",
        )
    ),
    Contract("post-callback-answer", "answer_callback"),
    Contract("delete-message", "delete_message"),
)
REGISTRY = {case.fixture: case for case in CASES}
