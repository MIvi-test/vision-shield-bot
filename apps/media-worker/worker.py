"""Consume B2 media tasks and publish a terminal event before ACK."""

import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid5

import pika
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

HERE = Path(__file__).resolve().parent
CONTRACTS = HERE.parents[1] / "packages" / "contracts"
WORKER_VERSION = "media-worker-0.1.0"
TASK_QUEUES = ("media.tasks.1", "media.tasks.2", "media.tasks.3", "media.exhausted")
PERMANENT = {"ACCESS_DENIED", "OBJECT_HASH_MISMATCH"}
EVENT_TYPES = ("media.requested", "media.completed", "media.rejected", "media.failed")


class InvalidTask(ValueError):
    pass


def load_contracts():
    paths = [
        *(CONTRACTS / "events").glob("*.schema.json"),
        CONTRACTS / "policies" / "media-profile.schema.json",
    ]
    documents = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
    registry = Registry().with_resources(
        (document["$id"], Resource.from_contents(document)) for document in documents
    )
    schemas = {
        event: Draft202012Validator(
            registry[
                f"https://contracts.vision-shield-bot.example/events/{event}.schema.json"
            ].contents,
            registry=registry,
        )
        for event in EVENT_TYPES
    }
    profile = json.loads((CONTRACTS / "policies" / "media-profile-v0.json").read_text())
    return schemas, profile


def task_from(body, message_id, validator, profile):
    if len(body) > 65536:
        raise InvalidTask
    try:
        event = json.loads(body)
        valid = validator.is_valid(event)
    except ValueError, RecursionError:
        raise InvalidTask from None
    if not valid:
        raise InvalidTask
    submission = event["submission_id"]
    operation = event["operation_id"]
    payload = event["payload"]
    source_parts = payload["source"]["key"].split("/")
    if (
        event["event_id"] != message_id
        or event["correlation_id"] != submission
        or payload["media_profile"] != profile
        or len(source_parts) != 4
        or source_parts[:2] != ["submissions", submission]
        or source_parts[3] != "original"
        or payload["target"]["key"]
        != (f"submissions/{submission}/{payload['asset_id']}/{operation}.jpg")
    ):
        raise InvalidTask
    try:
        if str(UUID(source_parts[2])) != source_parts[2]:
            raise InvalidTask
    except ValueError:
        raise InvalidTask from None
    return event


def perform(payload, environment):
    budget = payload["media_profile"]["decode"]["task_timeout_ms"] / 1000
    with (
        tempfile.TemporaryDirectory() as work,
        subprocess.Popen(  # noqa: S603 - fixed Python executable and worker script
            [sys.executable, str(HERE / "process.py"), work],
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as child,
    ):
        try:
            raw, _ = child.communicate(json.dumps(payload).encode(), timeout=budget)
        except subprocess.TimeoutExpired:
            return {"error": "TIMEOUT"}
        finally:
            if child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
    if child.returncode:
        return {"error": "INTERNAL"}
    try:
        return json.loads(raw)
    except ValueError:
        return {"error": "INTERNAL"}


def result_event(task, result, duration_ms):
    payload = task["payload"]
    details = {"asset_id": payload["asset_id"], "worker_version": WORKER_VERSION}
    if "error" in result:
        event_type = "media.failed"
        details["error"] = {"code": result["error"], "detail": ""}
    else:
        details.update(
            media_profile_version=payload["media_profile"]["media_profile_version"],
            duration_ms=duration_ms,
        )
        if "reason" in result:
            event_type = "media.rejected"
            details.update(
                reason_codes=[result["reason"]],
                detected_format=result["detected_format"],
            )
        else:
            event_type = "media.completed"
            details.update(result, metadata_removed=True)
    return {
        **task,
        "event_id": str(uuid5(UUID(task["operation_id"]), "media-worker.result")),
        "event_type": event_type,
        "causation_id": task["event_id"],
        "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "producer": "media-worker",
        "payload": details,
    }


def broker_history(properties):
    """Describe broker transitions without routing data or the task body."""
    fields = ("queue", "reason", "count", "time")
    return [
        {field: entry[field] for field in fields if field in entry}
        for entry in (properties.headers or {}).get("x-death", [])
    ]


def publish(channel, exchange, key, body, message_id=None):
    channel.basic_publish(
        exchange=exchange,
        routing_key=key,
        body=json.dumps(body).encode(),
        properties=pika.BasicProperties(
            content_type="application/json", delivery_mode=2, message_id=message_id
        ),
        mandatory=True,
    )


def handle(channel, method, properties, body, *, queue, schemas, profile, environment):
    try:
        task = task_from(
            body, properties.message_id, schemas["media.requested"], profile
        )
    except InvalidTask:
        publish(
            channel,
            "vision.dead",
            "media.dead",
            {
                "reason": "INVALID_TASK",
                "queue": queue,
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        )
        channel.basic_ack(method.delivery_tag)
        return
    start = time.monotonic()
    exhausted = queue == "media.exhausted"
    result = (
        {"error": "RETRIES_EXHAUSTED"}
        if exhausted
        else perform(task["payload"], environment)
    )
    if "error" in result:
        record = {
            "event_id": task["event_id"],
            "operation_id": task["operation_id"],
            "queue": queue,
            "error_code": result["error"],
        }
        if exhausted:
            record["x_death"] = broker_history(properties)
        print(json.dumps(record, default=str), flush=True)
        if not exhausted and result["error"] not in PERMANENT:
            channel.basic_reject(method.delivery_tag, requeue=False)
            return
    event = result_event(task, result, round((time.monotonic() - start) * 1000))
    key = event["event_type"]
    if not schemas[key].is_valid(event):
        raise RuntimeError("Invalid media result")
    publish(channel, "vision.results", key, event, event["event_id"])
    channel.basic_ack(method.delivery_tag)


def main():
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    schemas, profile = load_contracts()
    environment = {
        "MEDIA_STORAGE_ENDPOINT": os.environ.get(
            "MEDIA_STORAGE_ENDPOINT", "http://minio:9000"
        ),
        "MEDIA_STORAGE_PASSWORD": os.environ["MEDIA_STORAGE_PASSWORD"],
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    parameters = pika.ConnectionParameters(
        host=os.environ.get("MEDIA_BROKER_HOST", "rabbitmq"),
        virtual_host="pipeline",
        credentials=pika.PlainCredentials(
            "pipeline-media", os.environ["MEDIA_BROKER_PASSWORD"]
        ),
        heartbeat=120,
        blocked_connection_timeout=15,
    )
    connection = pika.BlockingConnection(parameters)
    try:
        channel = connection.channel()
        channel.confirm_delivery()
        channel.basic_qos(prefetch_count=1)
        for queue in TASK_QUEUES:
            channel.basic_consume(
                queue,
                lambda ch, method, props, body, queue=queue: handle(
                    ch,
                    method,
                    props,
                    body,
                    queue=queue,
                    schemas=schemas,
                    profile=profile,
                    environment=environment,
                ),
            )
        channel.start_consuming()
    finally:
        if connection.is_open:
            connection.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"Media worker stopped: {type(exc).__name__}", flush=True)
        raise SystemExit(1) from None
