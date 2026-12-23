"""Write-only quarantine storage and coordinated per-submission intake."""

import asyncio
import os
import tempfile
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from sqlalchemy import or_, select, text, tuple_
from sqlalchemy.orm import Session

from backend.database import InboxEvent, MediaAsset, Submission
from backend.fetcher import FetchError, download_submission_attachment
from backend.lifecycle import system_transition
from backend.max_endpoints import MockOrigin
from backend.media_intake import quarantine_key, register_quarantined


def quarantine_client():
    return object_client(
        os.environ["BACKEND_QUARANTINE_ENDPOINT"],
        os.environ["BACKEND_QUARANTINE_ACCESS_KEY"],
        os.environ["BACKEND_QUARANTINE_SECRET_KEY"],
    )


def object_client(endpoint: str, access_key: str, secret_key: str):
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or not access_key
        or not secret_key
        or (
            parsed.scheme == "http"
            and parsed.hostname not in {"minio", "localhost", "127.0.0.1", "::1"}
        )
    ):
        raise ValueError("Invalid quarantine endpoint")
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=30,
            retries={"max_attempts": 0},
            proxies={},
        ),
    )


def eligible_submissions(
    engine, *, source_id: str, bot_id: int, after=None, limit: int = 100
):
    with Session(engine) as session:
        query = (
            select(Submission.created_at, Submission.id)
            .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
            .where(
                Submission.status == "validating",
                or_(
                    Submission.next_fetch_at.is_(None),
                    Submission.next_fetch_at <= datetime.now(UTC),
                ),
                Submission.consent_id.is_not(None),
                InboxEvent.source_id == source_id,
                InboxEvent.bot_id == bot_id,
                InboxEvent.has_photo.is_(True),
                ~select(MediaAsset.id)
                .where(MediaAsset.submission_id == Submission.id)
                .exists(),
            )
            .order_by(Submission.created_at, Submission.id)
            .limit(limit)
        )
        if after is not None:
            query = query.where(tuple_(Submission.created_at, Submission.id) > after)
        return [(row.created_at, row.id) for row in session.execute(query)]


def still_eligible(engine, *, submission_id: UUID, source_id: str, bot_id: int) -> bool:
    with Session(engine) as session:
        return (
            session.scalar(
                select(Submission.id)
                .join(InboxEvent, InboxEvent.id == Submission.source_inbox_event_id)
                .where(
                    Submission.id == submission_id,
                    Submission.status == "validating",
                    or_(
                        Submission.next_fetch_at.is_(None),
                        Submission.next_fetch_at <= datetime.now(UTC),
                    ),
                    Submission.consent_id.is_not(None),
                    InboxEvent.source_id == source_id,
                    InboxEvent.bot_id == bot_id,
                    InboxEvent.has_photo.is_(True),
                    ~select(MediaAsset.id)
                    .where(MediaAsset.submission_id == Submission.id)
                    .exists(),
                )
            )
            is not None
        )


def quarantine_lock_id(submission_id: UUID) -> int:
    """Shared by the fetcher and the quarantine collector."""
    return int.from_bytes(submission_id.bytes[:8], "big", signed=True)


async def quarantine_submission(
    engine,
    bot,
    client,
    *,
    submission_id: UUID,
    source_id: str,
    bot_id: int,
    allowed_hosts: frozenset[str],
    emulator_origin: MockOrigin | None = None,
) -> str:
    """Use a DB advisory lock; each attempt gets a unique immutable object key."""
    lock_id = quarantine_lock_id(submission_id)
    with engine.connect() as connection:
        acquired = connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_id}
        )
        connection.commit()
        if not acquired:
            return "busy"
        try:
            if not await asyncio.to_thread(
                still_eligible,
                engine,
                submission_id=submission_id,
                source_id=source_id,
                bot_id=bot_id,
            ):
                return "not_eligible"
            with Session(engine) as session, session.begin():
                submission = session.execute(
                    select(Submission)
                    .where(Submission.id == submission_id)
                    .with_for_update()
                ).scalar_one()
                if submission.fetch_attempts >= 3:
                    system_transition(
                        session, submission, "rejected", "FETCH_RETRIES_EXHAUSTED"
                    )
                    return "rejected"
                submission.fetch_attempts += 1
                submission.next_fetch_at = datetime.now(UTC) + timedelta(
                    seconds=30 * submission.fetch_attempts
                )
            operation_id = uuid4()
            with tempfile.TemporaryFile() as temporary:
                metadata = await download_submission_attachment(
                    bot,
                    engine,
                    temporary,
                    submission_id=submission_id,
                    source_id=source_id,
                    bot_id=bot_id,
                    allowed_hosts=allowed_hosts,
                    emulator_origin=emulator_origin,
                )
                temporary.seek(0)
                await asyncio.to_thread(
                    client.put_object,
                    Bucket="quarantine",
                    Key=quarantine_key(submission_id, operation_id),
                    Body=temporary,
                    ContentLength=metadata.size_bytes,
                    ContentType="application/octet-stream",
                    IfNoneMatch="*",
                )
            return await asyncio.to_thread(
                register_quarantined,
                engine,
                submission_id=submission_id,
                operation_id=operation_id,
                sha256=metadata.sha256,
                size_bytes=metadata.size_bytes,
            )
        except Exception as exc:
            with Session(engine) as session, session.begin():
                submission = session.execute(
                    select(Submission)
                    .where(Submission.id == submission_id)
                    .with_for_update()
                ).scalar_one()
                if submission.status == "validating":
                    permanent = isinstance(exc, FetchError) and exc.permanent
                    if permanent or submission.fetch_attempts >= 3:
                        reason = exc.code if permanent else "FETCH_RETRIES_EXHAUSTED"
                        system_transition(session, submission, "rejected", reason)
            raise
        finally:
            try:
                connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": lock_id}
                )
                connection.commit()
            except Exception:
                connection.invalidate()
                raise
