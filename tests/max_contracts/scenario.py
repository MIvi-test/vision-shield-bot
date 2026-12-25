"""Synthetic inputs for HTTP and SDK calls, independent of recorded responses."""

from emulator_support import MANAGEMENT_HEADERS, add_user, send_events, upload_fixture

CHANNEL = -5001
USER = 2001
ORIGIN = "http://emulator"
BUTTON = {"type": "callback", "text": "synthetic-1012", "payload": "synthetic-1011"}
KEYBOARD = {"type": "inline_keyboard", "payload": {"buttons": [[BUTTON]]}}


async def setup(client):
    await add_user(client, USER)
    (
        await client.post(
            "/__test__/channels",
            headers=MANAGEMENT_HEADERS,
            json={"chat_id": CHANNEL, "title": "synthetic-1004", "owner_id": USER},
        )
    ).raise_for_status()


def incoming(**fields):
    return {"type": "message_created", "user_id": USER, **fields}


async def polling(client):
    yield "updates-empty"
    await send_events(
        client,
        incoming(text="synthetic-1005"),
        incoming(file_id=await upload_fixture(client)),
    )
    yield "updates-text-and-image"
    await send_events(client, incoming(text="synthetic-1007"))
    yield "updates-text"
    await send_events(client, incoming(file_id=await upload_fixture(client)))
    yield "updates-image"
    (post,) = await send_events(
        client, incoming(chat_id=CHANNEL, text="synthetic-1008")
    )
    yield "updates-channel-post"
    await send_events(
        client, incoming(forward_message_id=post["update"]["message"]["body"]["mid"])
    )
    yield "updates-forward"
    # The file case only observes the attachment metadata, not image decoding.
    file = (
        (
            await client.post(
                "/__test__/files",
                params={"name": "synthetic-file-1001.png"},
                headers=MANAGEMENT_HEADERS,
                content=bytes(9534),
            )
        )
        .raise_for_status()
        .json()
    )
    await send_events(client, incoming(file_id=file["file_id"], attachment_type="file"))
    yield "updates-file"


async def callback(client, mid):
    await send_events(
        client,
        {
            "type": "message_callback",
            "user_id": USER,
            "message_id": mid,
            "payload": BUTTON["payload"],
        },
    )
