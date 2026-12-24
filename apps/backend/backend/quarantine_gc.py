"""Conservative collection of abandoned Fetcher attempts in quarantine."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched
from uuid import UUID

from botocore.exceptions import ClientError

from backend.media_intake import quarantine_key
from backend.quarantine import quarantine_lock_id

PAGE_SIZE = 500
MAX_DELETES = 500
MIN_AGE = timedelta(hours=48)
BUCKET = "quarantine"
PREFIX = "submissions/"


@dataclass(frozen=True)
class Candidate:
    submission: UUID
    operation: UUID
    key: str
    etag: str
    modified: datetime


@dataclass
class Report:
    busy: bool = False
    scanned: int = 0
    candidates: int = 0
    attempted: int = 0
    deleted: int = 0
    changed: int = 0
    capped: bool = False


def candidate(item, cutoff: datetime) -> Candidate | None:
    key = item["Key"]
    parts = key.split("/")
    if len(parts) != 4 or item["LastModified"] > cutoff or not item.get("ETag"):
        return None
    try:
        submission, operation = UUID(parts[1]), UUID(parts[2])
    except ValueError:
        return None
    if operation.version != 4 or quarantine_key(submission, operation) != key:
        return None
    return Candidate(submission, operation, key, item["ETag"], item["LastModified"])


def unreferenced(db, items: list[Candidate]) -> list[Candidate]:
    if not items:
        return []
    rows = db.execute(
        """
        SELECT c.key
        FROM unnest(%s::uuid[], %s::uuid[], %s::text[]) AS c(submission, operation, key)
        JOIN submissions s ON s.id = c.submission
        WHERE s.status IN ('approved', 'rejected', 'review_required')
          AND NOT EXISTS (SELECT FROM gc_protected_keys p WHERE p.key = c.key)
          AND NOT EXISTS (SELECT FROM media_operations m WHERE m.id = c.operation)
          AND NOT EXISTS (
              SELECT FROM media_operations m WHERE m.submission_id = s.id
                AND m.state NOT IN ('completed', 'rejected', 'failed')
          )
        """,
        (
            [item.submission for item in items],
            [item.operation for item in items],
            [item.key for item in items],
        ),
    )
    keys = {row[0] for row in rows}
    return [item for item in items if item.key in keys]


def unchanged(storage, item: Candidate) -> bool:
    # List the exact prefix again without granting GetObject. A rewrite can
    # retain the same ETag when the bytes are identical.
    current = storage.list_objects_v2(Bucket=BUCKET, Prefix=item.key, MaxKeys=1)
    return any(
        obj["Key"] == item.key
        and obj["LastModified"] == item.modified
        and obj["ETag"] == item.etag
        for obj in current.get("Contents", [])
    )


def sweep(db, storage, items: tuple[Candidate, ...], report: Report, *, apply: bool):
    # Take the same bigint locks as Fetcher before opening a fresh SQL snapshot.
    with db.transaction():
        locks = {quarantine_lock_id(item.submission) for item in items}
        held = {
            row[0]
            for row in db.execute(
                "SELECT k FROM unnest(%s::bigint[]) k WHERE pg_try_advisory_xact_lock(k)",
                (list(locks),),
            )
        }
        locked = [i for i in items if quarantine_lock_id(i.submission) in held]
        for item in unreferenced(db, locked):
            if not unchanged(storage, item):
                report.changed += 1
                continue
            report.candidates += 1
            if apply:
                # A disconnected session loses all locks, including the global one.
                db.execute("SELECT 1")
                report.attempted += 1
                try:
                    storage.delete_object(
                        Bucket=BUCKET,
                        Key=item.key,
                        IfMatch=item.etag,
                    )
                    report.deleted += 1
                except ClientError as exc:
                    if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                        raise
                    report.changed += 1
            if report.candidates >= MAX_DELETES:
                report.capped = True
                return


def collect(db, storage, *, now: datetime, apply: bool = False) -> Report:
    """Use a dedicated autocommit connection and a fixed cutoff for the whole run."""
    # The two-int namespace cannot collide with Fetcher's single bigint locks.
    if not db.execute("SELECT pg_try_advisory_lock(218, 1)").fetchone()[0]:
        return Report(busy=True)
    report = Report()
    cutoff = now - MIN_AGE
    try:
        pages = storage.get_paginator("list_objects_v2").paginate(
            Bucket=BUCKET, Prefix=PREFIX, PaginationConfig={"PageSize": PAGE_SIZE}
        )
        for page in pages:
            objects = page.get("Contents", [])
            report.scanned += len(objects)
            old = [c for obj in objects if (c := candidate(obj, cutoff))]
            for group in batched(unreferenced(db, old), 25, strict=False):
                sweep(db, storage, group, report, apply=apply)
                if report.capped:
                    return report
        return report
    finally:
        db.execute("SELECT pg_advisory_unlock(218, 1)")
