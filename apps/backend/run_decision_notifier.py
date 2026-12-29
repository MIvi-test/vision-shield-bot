"""Standalone durable moderation-decision notifier."""

import asyncio

from backend.database import database_engine
from backend.decision_delivery import deliver_decision, pending_decisions
from backend.max_endpoints import configured_mock_origin
from backend.polling import create_bot, source_id
from backend.rate_limit import configured_outbound_limiter


async def run():
    configured_mock_origin()  # Validate the selected mode before connecting.
    limiter = configured_outbound_limiter()
    if limiter is None:
        raise ValueError("Decision notifier requires shared rate limit")
    engine, bot = database_engine(), create_bot()
    try:
        identity = await bot.get_me()
        source = source_id()
        while True:
            items = await asyncio.to_thread(
                pending_decisions, engine, source_id=source, bot_id=identity.user_id
            )
            if not items:
                await asyncio.sleep(5)
                continue
            for notification_id in items:
                result = await deliver_decision(
                    bot,
                    engine,
                    limiter,
                    notification_id,
                    source_id=source,
                    bot_id=identity.user_id,
                )
                print(f"Decision notification {notification_id}: {result}", flush=True)

    finally:
        await bot.close_session()
        limiter.client.close()
        engine.dispose()


def main():
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Decision notifier stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
