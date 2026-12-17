"""Standalone opt-in conservative publisher for approved MAX images."""

import asyncio
import os

from backend.database import database_engine
from backend.fetcher import checked_url
from backend.max_publisher import MaxPublisher, pending_publications
from backend.polling import create_bot, source_id
from backend.publication import (
    PublicationRecipient,
    deliver_publication,
    recover_publications,
)
from backend.quarantine import object_client
from backend.rate_limit import configured_outbound_limiter


async def run():
    if os.getenv("MAX_MODE", "mock") != "polling":
        raise ValueError("Publisher requires MAX_MODE=polling")
    limiter = configured_outbound_limiter()
    if limiter is None:
        raise ValueError("Publisher requires enforced shared rate limit")
    chat_id = int(os.environ["BACKEND_PUBLICATION_CHAT_ID"])
    if chat_id == 0:
        raise ValueError("Invalid publication target")
    hosts = frozenset(
        host.strip().lower()
        for host in os.environ["BACKEND_MAX_UPLOAD_HOSTS"].split(",")
        if host.strip()
    )
    if not hosts:
        raise ValueError("No upload hosts configured")
    for host in hosts:
        checked_url(f"https://{host}/", hosts)
    client = object_client(
        os.environ["BACKEND_PUBLISHER_ENDPOINT"],
        os.environ["BACKEND_PUBLISHER_ACCESS_KEY"],
        os.environ["BACKEND_PUBLISHER_SECRET_KEY"],
    )
    engine = database_engine()
    bot = create_bot()
    try:
        identity = await bot.get_me()
        source = source_id()
        recipient = PublicationRecipient(source, identity.user_id, chat_id)
        publisher = MaxPublisher(bot, client, chat_id=chat_id, upload_hosts=hosts)
        while True:
            await asyncio.to_thread(
                recover_publications, engine, source_id=source, bot_id=identity.user_id
            )
            operations = await asyncio.to_thread(
                pending_publications, engine, source_id=source, bot_id=identity.user_id
            )
            if not operations:
                await asyncio.sleep(5)
                continue
            for operation_id in operations:
                result = await deliver_publication(
                    engine,
                    operation_id,
                    publisher.send_prepared,
                    prepare=publisher.prepare,
                    limiter=limiter,
                    recipient=recipient,
                )
                print(f"Publication {operation_id}: {result}", flush=True)
                if result in {"rate_limited", "preparation_failed"}:
                    await asyncio.sleep(1)
    finally:
        await bot.close_session()
        client.close()
        limiter.client.close()
        engine.dispose()


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Publisher stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
