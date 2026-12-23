"""Run a read-only preview or schedule quarantine cleanup on UTC boundaries."""

import argparse
import json
import os
import time
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import psycopg
from backend.quarantine import object_client
from backend.quarantine_gc import collect


def next_run(now: datetime, hours: int) -> datetime:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start + timedelta(hours=(now.hour // hours + 1) * hours)


def run(*, apply: bool) -> int:
    try:
        with (
            psycopg.connect(
                autocommit=True,
                connect_timeout=5,
                options="-c default_transaction_read_only=on -c statement_timeout=30000",
            ) as db,
            closing(
                object_client(
                    "http://minio:9000", "pipeline-gc", os.environ["MINIO_GC_PASSWORD"]
                )
            ) as storage,
        ):
            report = collect(db, storage, now=datetime.now(UTC), apply=apply)
        print(json.dumps({"apply": apply, **asdict(report)}), flush=True)
        return 0
    except Exception as exc:
        # Database and S3 error messages may include credentials or object keys.
        print(json.dumps({"apply": apply, "error": type(exc).__name__}), flush=True)
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interval-hours", type=int, choices=(12, 24))
    parser.add_argument("--mode", choices=("dry-run", "apply"), default="dry-run")
    args = parser.parse_args()
    if args.interval_hours is None:
        if args.mode == "apply":
            parser.error("--mode apply requires --interval-hours")
        return run(apply=False)
    while True:
        now = datetime.now(UTC)
        when = next_run(now, args.interval_hours)
        print(
            json.dumps({"next_run": when.isoformat(), "apply": args.mode == "apply"}),
            flush=True,
        )
        time.sleep((when - now).total_seconds())
        run(apply=args.mode == "apply")


if __name__ == "__main__":
    raise SystemExit(main())
