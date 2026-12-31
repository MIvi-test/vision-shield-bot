"""Delivery and logging rules of the media worker without a broker."""

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID, uuid5

import pika
import pytest
from pika.exceptions import NackError

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "packages/contracts/events/examples/media.requested.webp.json"
spec = importlib.util.spec_from_file_location(
    "media_worker", ROOT / "apps/media-worker/worker.py"
)
assert spec and spec.loader
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
SCHEMAS, PROFILE = worker.load_contracts()


@pytest.fixture
def deliver(monkeypatch):
    def run(result=None, *, queue="media.tasks.1", body=None, headers=None):
        task = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        perform = Mock(return_value=result)
        monkeypatch.setattr(worker, "perform", perform)
        channel = Mock()
        worker.handle(
            channel,
            Mock(delivery_tag=7),
            pika.BasicProperties(message_id=task["event_id"], headers=headers),
            json.dumps(task).encode() if body is None else body,
            queue=queue,
            schemas=SCHEMAS,
            profile=PROFILE,
            environment={},
        )
        return task, channel, perform

    return run


def published(channel):
    channel.basic_publish.assert_called_once()
    call = channel.basic_publish.call_args.kwargs
    return call["exchange"], call["routing_key"], json.loads(call["body"])


def test_rejected_file_is_published_before_ack(deliver):
    task, channel, _ = deliver({"reason": "CORRUPTED_IMAGE", "detected_format": "jpeg"})
    exchange, key, event = published(channel)
    assert (exchange, key) == ("vision.results", "media.rejected")
    assert event["payload"]["reason_codes"] == ["CORRUPTED_IMAGE"]
    assert event["event_id"] == str(
        uuid5(UUID(task["operation_id"]), "media-worker.result")
    )
    assert [call[0] for call in channel.method_calls] == ["basic_publish", "basic_ack"]


def test_unconfirmed_result_keeps_the_task(monkeypatch):
    task = EXAMPLE.read_bytes()
    monkeypatch.setattr(
        worker,
        "perform",
        Mock(return_value={"reason": "CORRUPTED_IMAGE", "detected_format": "jpeg"}),
    )
    channel = Mock()
    channel.basic_publish.side_effect = NackError([])
    with pytest.raises(NackError):
        worker.handle(
            channel,
            Mock(delivery_tag=7),
            pika.BasicProperties(message_id=json.loads(task)["event_id"]),
            task,
            queue="media.tasks.1",
            schemas=SCHEMAS,
            profile=PROFILE,
            environment={},
        )
    channel.basic_ack.assert_not_called()


def test_temporary_error_is_logged_and_left_to_the_broker(deliver, capsys):
    task, channel, _ = deliver({"error": "STORAGE_UNAVAILABLE"})
    channel.basic_reject.assert_called_once_with(7, requeue=False)
    channel.basic_publish.assert_not_called()
    channel.basic_ack.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {
        "event_id": task["event_id"],
        "operation_id": task["operation_id"],
        "queue": "media.tasks.1",
        "error_code": "STORAGE_UNAVAILABLE",
    }


@pytest.mark.parametrize("code", sorted(worker.PERMANENT))
def test_permanent_error_is_final(deliver, code):
    _, channel, _ = deliver({"error": code})
    _, key, event = published(channel)
    assert key == "media.failed"
    assert event["payload"]["error"]["code"] == code
    channel.basic_ack.assert_called_once_with(7)
    channel.basic_reject.assert_not_called()


def test_finalizer_logs_safe_broker_history(deliver, capsys):
    death = {
        "queue": "media.tasks.3",
        "reason": "rejected",
        "count": 1,
        "time": datetime(2026, 12, 30, tzinfo=UTC),
        "exchange": "vision.tasks",
        "routing-keys": ["media.task"],
    }
    _, channel, perform = deliver(queue="media.exhausted", headers={"x-death": [death]})
    perform.assert_not_called()
    _, key, event = published(channel)
    assert key == "media.failed"
    assert event["payload"]["error"]["code"] == "RETRIES_EXHAUSTED"
    record = json.loads(capsys.readouterr().out)
    assert record["error_code"] == "RETRIES_EXHAUSTED"
    assert record["x_death"] == [
        {
            "queue": "media.tasks.3",
            "reason": "rejected",
            "count": 1,
            "time": "2026-12-30 00:00:00+00:00",
        }
    ]


def test_invalid_task_goes_to_dead_letters_without_its_body(deliver):
    _, channel, perform = deliver(body=b"synthetic private body")
    perform.assert_not_called()
    exchange, key, record = published(channel)
    assert (exchange, key) == ("vision.dead", "media.dead")
    assert record["reason"] == "INVALID_TASK"
    assert "private" not in json.dumps(record)
    channel.basic_ack.assert_called_once_with(7)
