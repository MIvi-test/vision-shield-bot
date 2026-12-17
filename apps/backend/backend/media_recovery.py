"""Explicit, version-guarded operator recovery after diagnosing pipeline failure."""

import argparse
import copy
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database import MediaOperation, MediaOutbox, Submission, database_engine
from backend.lifecycle import system_transition


def recover_media(engine, operation_id: UUID, *, version: int, action: str) -> UUID:
    if action not in {"retry", "mark-exhausted"}:
        raise ValueError("Invalid recovery action")
    with Session(engine) as session, session.begin():
        operation = session.execute(
            select(MediaOperation)
            .where(MediaOperation.id == operation_id)
            .with_for_update()
        ).scalar_one()
        submission = session.execute(
            select(Submission)
            .where(Submission.id == operation.submission_id)
            .with_for_update()
        ).scalar_one()
        if submission.version != version:
            raise ValueError("Submission version changed")
        if action == "mark-exhausted":
            if operation.state != "pending" or submission.status != "validating":
                raise ValueError(
                    "Only diagnosed pending operations can be marked exhausted"
                )
            operation.state = "failed"
            system_transition(
                session, submission, "processing_failed", "MEDIA_RETRIES_EXHAUSTED"
            )
            return operation.id
        if operation.state != "failed" or submission.status != "processing_failed":
            raise ValueError("Only a failed operation can be restarted")
        old = session.execute(
            select(MediaOutbox).where(MediaOutbox.operation_id == operation_id)
        ).scalar_one()
        if old.published_at is None:
            raise ValueError("Unpublished outbox must be repaired and dispatched first")
        new_id, outbox_id, event_id = uuid4(), uuid4(), uuid4()
        event = copy.deepcopy(old.event)
        target = f"submissions/{submission.id}/{operation.asset_id}/{new_id}.jpg"
        event.update(
            operation_id=str(new_id),
            event_id=str(event_id),
            causation_id=str(outbox_id),
            occurred_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )
        event["payload"]["target"]["key"] = target
        session.add(
            MediaOperation(
                id=new_id,
                submission_id=submission.id,
                asset_id=operation.asset_id,
                request_event_id=event_id,
                profile_version=operation.profile_version,
                target_key=target,
                state="pending",
            )
        )
        session.flush()
        session.add(
            MediaOutbox(
                id=outbox_id, event_id=event_id, operation_id=new_id, event=event
            )
        )
        system_transition(session, submission, "validating", "MEDIA_RESTARTED")
        return new_id


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["retry", "mark-exhausted"])
    parser.add_argument("operation_id", type=UUID)
    parser.add_argument("--version", type=int, required=True)
    args = parser.parse_args()
    engine = database_engine()
    try:
        print(
            recover_media(
                engine, args.operation_id, version=args.version, action=args.action
            )
        )
    except Exception as exc:
        print(f"Recovery refused: {type(exc).__name__}")
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
