"""Standalone opt-in MAX attachment fetcher for S2."""

import asyncio

from backend.database import database_engine
from backend.fetcher import FetchError, configured_attachment_access
from backend.polling import create_bot, source_id
from backend.quarantine import (
    eligible_submissions,
    quarantine_client,
    quarantine_submission,
)


async def run():
    hosts, emulator_origin = configured_attachment_access("BACKEND_ATTACHMENT_HOSTS")
    client = quarantine_client()
    engine = database_engine()
    bot = create_bot()
    try:
        identity = await bot.get_me()
        source = source_id()
        cursor = None
        while True:
            candidates = await asyncio.to_thread(
                eligible_submissions,
                engine,
                source_id=source,
                bot_id=identity.user_id,
                after=cursor,
            )
            if not candidates:
                cursor = None
                await asyncio.sleep(30)
                continue
            for created_at, submission_id in candidates:
                cursor = (created_at, submission_id)
                try:
                    result = await quarantine_submission(
                        engine,
                        bot,
                        client,
                        submission_id=submission_id,
                        source_id=source,
                        bot_id=identity.user_id,
                        allowed_hosts=hosts,
                        emulator_origin=emulator_origin,
                    )
                    print(f"Quarantine {submission_id}: {result}", flush=True)
                except FetchError as exc:
                    print(f"Quarantine {submission_id}: {exc.code}", flush=True)
                except Exception as exc:
                    print(
                        f"Quarantine {submission_id}: {type(exc).__name__}", flush=True
                    )
    finally:
        await bot.close_session()
        client.close()
        engine.dispose()


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Quarantine stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
