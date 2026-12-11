"""Verify the Compose RabbitMQ topology with synthetic Media/CV consumers."""

import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pika
from pika.adapters.blocking_connection import BlockingChannel
from pika.exceptions import ChannelClosedByBroker, UnroutableError
from smoke_compose import ROOT, ComposeSmoke

EXAMPLES = ROOT / "packages" / "contracts" / "events" / "examples"
CRASH_EXIT = 42


@contextmanager
def connect(port, username, password):
    connection = pika.BlockingConnection(
        pika.ConnectionParameters(
            host="127.0.0.1",
            port=port,
            virtual_host="pipeline",
            credentials=pika.PlainCredentials(username, password),
            blocked_connection_timeout=15,
        )
    )
    try:
        yield connection.channel()
    finally:
        if connection.is_open:
            connection.close()


def receive(channel, queue, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        method, properties, body = channel.basic_get(queue, auto_ack=False)
        if method is not None:
            return method, properties.headers or {}, body
        assert time.monotonic() < deadline, f"Timed out waiting for {queue}"
        time.sleep(0.15)


def publish(channel, exchange, key, body):
    channel.basic_publish(
        exchange,
        key,
        body,
        mandatory=True,
        properties=pika.BasicProperties(delivery_mode=2),
    )


def task_body(stage):
    name = {"media": "media.requested.webp", "cv": "cv.requested.nature"}[stage]
    task = json.loads((EXAMPLES / f"{name}.json").read_text())
    task["event_id"] = str(uuid4())
    task["operation_id"] = str(uuid4())
    return json.dumps(task).encode()


def deaths(headers):
    return {
        (entry["queue"], entry["reason"]): entry["count"]
        for entry in headers["x-death"]
    }


def managed_retries(dispatcher, worker, results):
    with dispatcher() as sender, worker() as receiver:
        sender.confirm_delivery()
        outcomes = {task_body("media"): stage for stage in (1, 2, 3, None)}
        for body in outcomes:
            publish(sender, "vision.tasks", "media.task", body)

        expected_deaths = {}
        last_reject = {}
        for stage in range(1, 4):
            pending = {
                body
                for body, success in outcomes.items()
                if success is None or success >= stage
            }
            queue = f"media.tasks.{stage}"
            for _ in range(len(pending)):
                method, headers, body = receive(receiver, queue, timeout=75)
                pending.remove(body)
                assert method.redelivered == (stage > 1), (queue, headers)
                assert headers.get("x-delivery-count", 0) == stage - 1, (queue, headers)
                if stage > 1:
                    delay = {2: 10, 3: 50}[stage]
                    elapsed = time.monotonic() - last_reject[body]
                    assert elapsed >= delay - 0.1, (queue, elapsed)
                    print(f"{queue} after reject: {elapsed:.2f} s", flush=True)
                    assert deaths(headers) == expected_deaths
                if stage == outcomes[body]:
                    receiver.basic_ack(method.delivery_tag)
                else:
                    last_reject[body] = time.monotonic()
                    receiver.basic_reject(method.delivery_tag, requeue=False)
            expected_deaths[(queue, "rejected")] = 1
            if stage < 3:
                delay = {1: 10, 2: 50}[stage]
                expected_deaths[(f"media.delay.{delay}s", "expired")] = 1

        method, headers, body = receive(receiver, "media.exhausted")
        assert body in outcomes and outcomes[body] is None
        assert deaths(headers) == expected_deaths
        task = json.loads(body)
        result = json.loads(
            (EXAMPLES / "media.failed.retries-exhausted.json").read_text()
        )
        result["causation_id"] = task["event_id"]
        result["operation_id"] = task["operation_id"]
        result["event_id"] = str(
            uuid5(UUID(task["operation_id"]), "media-worker.result")
        )
        result["payload"]["asset_id"] = task["payload"]["asset_id"]
        result_body = json.dumps(result).encode()
        receiver.confirm_delivery()
        publish(receiver, "vision.results", "media.failed", result_body)
        receiver.basic_ack(method.delivery_tag)
        with results() as backend:
            result_method, _, received = receive(backend, "backend.results.1")
            assert received == result_body
            assert (
                json.loads(received)["payload"]["error"]["code"] == "RETRIES_EXHAUSTED"
            )
            backend.basic_ack(result_method.delivery_tag)
        for queue in (
            "media.tasks.1",
            "media.tasks.2",
            "media.tasks.3",
            "media.exhausted",
        ):
            assert receiver.basic_get(queue)[0] is None, queue
        print(
            "Managed rejects: initial success, Retry 1/2 success, exhaustion",
            flush=True,
        )


def crash_consumer(port, queue):
    # Exit without AMQP connection/channel close, ACK, reject, or requeue.
    with connect(port, "pipeline-cv", os.environ["SMOKE_CV_PASSWORD"]) as channel:
        channel.basic_qos(prefetch_count=1)
        for method, properties, body in channel.consume(queue, inactivity_timeout=75):
            if method is None:
                raise RuntimeError(f"No delivery in {queue}")
            print(
                json.dumps(
                    [method.redelivered, properties.headers or {}, body.decode()],
                    default=str,
                ),
                flush=True,
            )
            os._exit(CRASH_EXIT)


def connection_losses(port, dispatcher, worker, password):
    with dispatcher() as sender:
        sender.confirm_delivery()
        body = task_body("cv")
        publish(sender, "vision.tasks", "cv.task", body)
    # The first delivery after DLX exposes the accumulated count from DLX.
    # After another connection loss, the header reflects the current queue.
    previous_crash_started = None
    for stage, first_count in enumerate((0, 4, 8), start=1):
        queue = f"cv.tasks.{stage}"
        counts = (first_count, 1, 2, 3)
        for turn, count in enumerate(counts):
            crash_started = time.monotonic()
            process = subprocess.run(
                [sys.executable, __file__, "--crash", str(port), queue],
                capture_output=True,
                text=True,
                env={**os.environ, "SMOKE_CV_PASSWORD": password},
                timeout=85,
            )
            assert process.returncode == CRASH_EXIT, (
                queue,
                process.returncode,
                process.stderr,
            )
            redelivered, headers, received = json.loads(process.stdout)
            assert received.encode() == body
            assert redelivered == (count > 0)
            assert headers.get("x-delivery-count") == (count or None), (queue, headers)
            if turn == 0 and previous_crash_started is not None:
                elapsed = time.monotonic() - previous_crash_started
                assert elapsed >= {2: 10, 3: 50}[stage] - 0.1, (queue, elapsed)
                print(f"{queue} after connection loss: {elapsed:.2f} s", flush=True)
            previous_crash_started = crash_started
        print(f"{queue}: delivery counts {counts}", flush=True)
    with worker() as receiver:
        method, headers, received = receive(receiver, "cv.exhausted")
        assert received == body
        assert deaths(headers) == {
            **{(f"cv.tasks.{stage}", "delivery_limit"): 1 for stage in range(1, 4)},
            ("cv.delay.10s", "expired"): 1,
            ("cv.delay.50s", "expired"): 1,
        }
        receiver.basic_ack(method.delivery_tag)
        for queue in ("cv.tasks.1", "cv.tasks.2", "cv.tasks.3", "cv.exhausted"):
            assert receiver.basic_get(queue)[0] is None, queue
    print("Connection losses: each stage advanced, then cv.exhausted", flush=True)


def expect_denied(
    action: Callable[[BlockingChannel], object], channel: BlockingChannel
) -> None:
    try:
        action(channel)
    except ChannelClosedByBroker as exc:
        assert exc.reply_code == 403, exc.reply_code
    else:
        raise AssertionError("RabbitMQ allowed a forbidden operation")


def routing_permissions(dispatcher, worker, admin):
    with dispatcher() as sender:
        sender.confirm_delivery()
        try:
            publish(sender, "vision.tasks", "media.tasks.2", b"unroutable")
        except UnroutableError:
            pass
        else:
            raise AssertionError("Dispatcher routed a task directly to Retry 1")
    for action in (
        lambda ch: ch.basic_get("cv.tasks.1"),
        lambda ch: ch.basic_get("media.delay.10s"),
        lambda ch: ch.queue_declare("smoke.forbidden"),
        lambda ch: publish(ch, "vision.retry", "media.10s", b"forbidden"),
        lambda ch: publish(ch, "vision.results", "cv.completed", b"forbidden"),
        lambda ch: publish(ch, "vision.dead", "cv.dead", b"forbidden"),
    ):
        with worker() as channel:
            channel.confirm_delivery()
            expect_denied(action, channel)
    with worker() as source, admin() as reader:
        source.confirm_delivery()
        publish(source, "vision.dead", "media.dead", b"synthetic DLQ diagnostic")
        method, _, body = receive(reader, "media.dlq")
        assert body == b"synthetic DLQ diagnostic"
        reader.basic_ack(method.delivery_tag)
    print("ACL, mandatory routing and diagnostic DLQ checks passed", flush=True)


def recover_dead_letter_route(smoke, admin, dispatcher, worker):
    # Wait until the broker reports the missing route before restoring it.
    with admin() as channel, dispatcher() as sender, worker() as receiver:
        channel.queue_unbind("media.delay.10s", "vision.retry", "media.10s")
        sender.confirm_delivery()
        body = task_body("media")
        publish(sender, "vision.tasks", "media.task", body)
        method, _, received = receive(receiver, "media.tasks.1")
        assert received == body
        receiver.basic_reject(method.delivery_tag, requeue=False)
        deadline = time.monotonic() + 30
        while True:
            logs = smoke.run("logs", "--no-color", "rabbitmq")
            if "no queue bound" in logs and "media.10s" in logs:
                break
            assert time.monotonic() < deadline, "Missing DLX route was not reported"
            time.sleep(0.5)
        assert receiver.basic_get("media.tasks.2")[0] is None
        channel.queue_bind("media.delay.10s", "vision.retry", "media.10s")
    with worker() as receiver:
        method, headers, received = receive(receiver, "media.tasks.2", timeout=245)
        assert received == body
        assert deaths(headers) == {
            ("media.tasks.1", "rejected"): 1,
            ("media.delay.10s", "expired"): 1,
        }
        receiver.basic_ack(method.delivery_tag)
    print(
        "at-least-once DLX: retained task delivered after restoring its route",
        flush=True,
    )


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    with tempfile.TemporaryDirectory(prefix="vision-shield-rabbitmq-") as directory:
        work = Path(directory)
        smoke = ComposeSmoke(work, ROOT / "tmp" / "rabbitmq-smoke")
        roles = {
            "dispatcher": "DISPATCHER",
            "media": "MEDIA",
            "cv": "CV",
            "backend-results": "RESULTS",
            "fetch": "FETCH",
        }
        passwords = {role: secrets.token_hex(24) for role in roles}
        smoke.credentials.update(
            {
                f"RABBITMQ_PIPELINE_{variable}_PASSWORD": passwords[role]
                for role, variable in roles.items()
            }
        )
        smoke.write_environment()
        with (work / "override.yaml").open("a") as override:
            override.write('  rabbitmq:\n    ports: !override ["127.0.0.1::5672"]\n')
        try:
            smoke.run("up", "-d", "--wait", "rabbitmq")
            smoke.run("run", "--rm", "rabbitmq-init")
            smoke.run("run", "--rm", "rabbitmq-init")
            print(
                "RabbitMQ "
                + smoke.run(
                    "exec",
                    "-T",
                    "rabbitmq",
                    "rabbitmq-diagnostics",
                    "-q",
                    "server_version",
                ),
                flush=True,
            )
            port = int(smoke.url("rabbitmq", "5672").rsplit(":", 1)[1])

            def dispatcher():
                return connect(port, "pipeline-dispatcher", passwords["dispatcher"])

            def media():
                return connect(port, "pipeline-media", passwords["media"])

            def cv():
                return connect(port, "pipeline-cv", passwords["cv"])

            def results():
                return connect(
                    port, "pipeline-backend-results", passwords["backend-results"]
                )

            def admin():
                return connect(
                    port, "vision_shield", smoke.credentials["RABBITMQ_PASSWORD"]
                )

            routing_permissions(dispatcher, media, admin)
            with ThreadPoolExecutor(max_workers=2) as pool:
                crashes = pool.submit(
                    connection_losses, port, dispatcher, cv, passwords["cv"]
                )
                managed_retries(dispatcher, media, results)
                crashes.result()
            recover_dead_letter_route(smoke, admin, dispatcher, media)
        finally:
            try:
                smoke.diagnostics()
            finally:
                smoke.run("down", "--volumes", "--remove-orphans")
                print(f"Docker diagnostics: {smoke.artifacts}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--crash":
        crash_consumer(int(sys.argv[2]), sys.argv[3])
    else:
        main()
