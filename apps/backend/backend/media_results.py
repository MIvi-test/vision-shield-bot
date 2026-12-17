"""Validate media results and apply each one transactionally."""

import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid5

import pika
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from backend.database import (
    MediaOperation,
    ProcessedEvent,
    Submission,
    database_engine,
)
from backend.lifecycle import system_transition

CONTRACTS = Path(__file__).resolve().parents[3] / "packages" / "contracts"
SCHEMA_BASE = "https://contracts.vision-shield-bot.example/events/"
MEDIA_TYPES = {"media.completed", "media.rejected", "media.failed"}


class UnsupportedResult(ValueError):
    """A result for another consumer, which must not be discarded."""


def load_validators():
    paths = list((CONTRACTS / "events").glob("*.schema.json")) + list(
        (CONTRACTS / "policies").glob("*.schema.json")
    )
    documents = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    registry = Registry().with_resources(
        (document["$id"], Resource.from_contents(document)) for document in documents
    )
    return {
        event_type: Draft202012Validator(
            registry[SCHEMA_BASE + event_type + ".schema.json"].contents,
            registry=registry,
        )
        for event_type in MEDIA_TYPES
    }


def validate_result(body: bytes, validators) -> dict:
    if len(body) > 65536:
        raise ValueError("Слишком большое событие")
    try:
        event = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Некорректное событие") from exc
    if isinstance(event, dict) and event.get("event_type") in (
        "cv.completed",
        "cv.failed",
    ):
        raise UnsupportedResult("CV result requires a CV consumer")
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("event_type"), str)
        or event["event_type"] not in MEDIA_TYPES
    ):
        raise ValueError("Неподдерживаемое событие")
    if not validators[event["event_type"]].is_valid(event):
        raise ValueError("Событие не соответствует контракту")
    operation_id = UUID(event["operation_id"])
    if UUID(event["event_id"]) != uuid5(operation_id, "media-worker.result"):
        raise ValueError("Неверный ID результата")
    if event["correlation_id"] != event["submission_id"]:
        raise ValueError("Неверная корреляция результата")
    return event


def apply_result(engine, event: dict) -> str:
    """Return applied, stale or duplicate; caller ACKs only after this commits."""
    event_id = UUID(event["event_id"])
    operation_id = UUID(event["operation_id"])
    payload = event["payload"]
    with Session(engine) as session, session.begin():
        inserted = session.execute(
            insert(ProcessedEvent)
            .values(
                consumer="media-results",
                event_id=event_id,
                processed_at=datetime.now(UTC),
            )
            .on_conflict_do_nothing()
            .returning(ProcessedEvent.event_id)
        ).scalar_one_or_none()
        if inserted is None:
            return "duplicate"
        operation = session.execute(
            select(MediaOperation)
            .where(MediaOperation.id == operation_id)
            .with_for_update()
        ).scalar_one_or_none()
        if operation is None:
            return "stale"
        submission = session.execute(
            select(Submission)
            .where(Submission.id == operation.submission_id)
            .with_for_update()
        ).scalar_one()
        if (
            operation.submission_id != UUID(event["submission_id"])
            or operation.asset_id != UUID(payload["asset_id"])
            or operation.request_event_id != UUID(event["causation_id"])
            or (
                "media_profile_version" in payload
                and payload["media_profile_version"] != operation.profile_version
            )
        ):
            raise ValueError("Результат не соответствует операции")
        if operation.state != "pending" or submission.status != "validating":
            return "stale"
        kind = event["event_type"]
        if kind == "media.completed":
            sanitized = payload["sanitized"]
            if sanitized["key"] != operation.target_key:
                raise ValueError("Неожиданный ключ очищенного объекта")
            operation.sanitized_sha256 = sanitized["sha256"]
            operation.sanitized_size = sanitized["size_bytes"]
            operation.state = "completed"
            new_status, reason = "review_required", "MEDIA_COMPLETED"
        elif kind == "media.rejected":
            operation.state = "rejected"
            new_status, reason = "rejected", payload["reason_codes"][0]
        else:
            operation.state = "failed"
            # System failures require a controlled restart, not moderator approval.
            new_status, reason = "processing_failed", "MEDIA_PROCESSING_FAILED"
        system_transition(session, submission, new_status, reason)
    return "applied"


def invalid_result_diagnostic(body: bytes, queue: str) -> bytes:
    """Retain only bounded UUID correlation, never arbitrary untrusted strings."""
    diagnostic = {
        "reason": "INVALID_RESULT",
        "queue": queue,
        "body_sha256": hashlib.sha256(body).hexdigest(),
    }
    if len(body) <= 65536:
        try:
            value = json.loads(body)
            if isinstance(value, dict):
                for key in ("event_id", "operation_id", "submission_id"):
                    candidate = value.get(key)
                    if isinstance(candidate, str) and len(candidate) == 36:
                        try:
                            diagnostic[key] = str(UUID(candidate))
                        except ValueError:
                            pass
        except ValueError, UnicodeDecodeError:
            pass
    return json.dumps(diagnostic).encode("utf-8")


def handle_delivery(
    engine, validators, channel, delivery_tag: int, body: bytes, queue: str
) -> None:
    """ACK only after commit or confirmed diagnostic publication."""
    try:
        event = validate_result(body, validators)
        apply_result(engine, event)
    except UnsupportedResult:
        channel.basic_nack(delivery_tag, requeue=True)
        channel.stop_consuming()
        print("Получен результат CV: обработчик остановлен", flush=True)
        return
    except ValueError:
        # Untrusted body can contain secrets: dead-letter only a digest and
        # bounded metadata, never copy the original body or headers.
        diagnostic = invalid_result_diagnostic(body, queue)
        channel.basic_publish(
            exchange="vision.dead",
            routing_key="backend.dead",
            body=diagnostic,
            properties=pika.BasicProperties(
                content_type="application/json", delivery_mode=2
            ),
            mandatory=True,
        )
        channel.basic_ack(delivery_tag)
        return
    except Exception:
        # The S2-01 B2 policy routes rejection to the next retry stage or DLQ.
        channel.basic_reject(delivery_tag, requeue=False)
        return
    channel.basic_ack(delivery_tag)


def run() -> None:
    validators = load_validators()
    engine = database_engine()
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    connection = None
    try:
        params = pika.URLParameters(os.environ["BACKEND_RESULTS_AMQP_URL"])
        params.heartbeat = 60
        params.socket_timeout = 10
        connection = pika.BlockingConnection(params)
        channel = connection.channel()
        channel.basic_qos(prefetch_count=1)
        channel.confirm_delivery()

        for queue in ("backend.results.1", "backend.results.2", "backend.results.3"):

            def on_message(ch, method, properties, body, queue_name=queue):
                handle_delivery(
                    engine, validators, ch, method.delivery_tag, body, queue_name
                )

            channel.basic_consume(queue=queue, on_message_callback=on_message)
        channel.start_consuming()
    finally:
        if connection is not None and connection.is_open:
            connection.close()
        engine.dispose()


def main() -> None:
    try:
        run()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Consumer остановлен: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None
