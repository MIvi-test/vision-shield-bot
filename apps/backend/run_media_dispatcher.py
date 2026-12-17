"""Publish transactional media outbox entries."""

from backend.delivery import run_media_dispatcher

if __name__ == "__main__":
    try:
        run_media_dispatcher()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Media dispatcher stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None
