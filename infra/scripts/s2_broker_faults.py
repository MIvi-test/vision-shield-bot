"""Extended acceptance on the disposable S2 project only."""

import json
from textwrap import dedent

from pika.exceptions import NackError
from smoke_compose import ROOT, require


def queue_photo(smoke, image):
    smoke.run("stop", "media-worker")
    upload = smoke.control("/files?name=broker.png", image)
    smoke.send(file_id=upload["file_id"])
    smoke.until(
        lambda: smoke.queue_counts().get("media.tasks.1") == (1, 0),
        "fresh task for broker fault",
    )


def check_delays(events):
    queues = ["media.tasks.1", "media.tasks.2", "media.tasks.3", "media.exhausted"]
    require([e["queue"] for e in events] == queues, "Unexpected Media retry path")
    require(len({e["event_id"] for e in events}) == 1, "Task changed on retry")
    require(
        [e["error_code"] for e in events]
        == ["STORAGE_UNAVAILABLE"] * 3 + ["RETRIES_EXHAUSTED"],
        "Unexpected Media failure",
    )
    delays = [round(events[i]["time"] - events[i - 1]["time"], 2) for i in (1, 2)]
    require(delays[0] >= 9.9 and delays[1] >= 49.9, "RabbitMQ skipped a retry delay")
    return delays


def exhaust_retries(smoke, image):
    queue_photo(smoke, image)
    # Only this one-off worker sees an unreachable storage endpoint. Keep
    # consuming until the real finalizer has published and ACKed the failure.
    code = dedent("""
        import sys, time
        sys.path.insert(0, "/app/apps/media-worker")
        import worker
        handle = worker.handle
        def observe(*args, **kwargs):
            print("Delivery", time.monotonic(), flush=True)
            handle(*args, **kwargs)
            if kwargs["queue"] == "media.exhausted":
                raise SystemExit(0)
        worker.handle = observe
        worker.main()
    """)
    output = smoke.run(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "-e",
        "MEDIA_STORAGE_ENDPOINT=http://127.0.0.1:1",
        "media-worker",
        "python",
        "-c",
        code,
        timeout=150,
    )
    events = []
    for line in output.splitlines():
        if line.startswith("Delivery "):
            events.append({"time": float(line.split()[1])})
        elif line.startswith("{"):
            events[-1].update(json.loads(line))
    delays = check_delays(events)
    smoke.until(
        lambda: (
            smoke.sql(
                "SELECT count(*) FROM submissions WHERE status='processing_failed'"
            )
            == 1
        ),
        "failure applied by Backend",
    )
    return {"retry_delays_s": delays, "result": "RETRIES_EXHAUSTED"}


def fill_results(smoke):
    policies = json.loads((ROOT / "infra/rabbitmq/definitions.json").read_text())[
        "policies"
    ]
    limit = next(
        p["definition"]["max-length"]
        for p in policies
        if p["name"] == "backend.results.1"
    )
    require(0 < limit <= 1024, "Unexpected queue capacity for bounded smoke")
    connection = smoke.media_connection()
    try:
        channel = connection.channel()
        channel.confirm_delivery()
        # Quorum queues may accept a small overshoot before rejecting publishers.
        for accepted in range(limit + 32):
            try:
                smoke.publish_saved_result(channel)
            except NackError:
                require(accepted >= limit, "Results queue rejected a message early")
                return accepted
    finally:
        connection.close()
    raise AssertionError("Results queue did not reject overflow")


def check_backpressure(smoke, image):
    queue_photo(smoke, image)
    smoke.run("stop", "media-results")
    require(
        smoke.queue_counts()["backend.results.1"] == (0, 0),
        "Pending results before saturation",
    )
    before = smoke.state()
    accepted = fill_results(smoke)
    # rabbitmqctl reports sampled metrics, which may still show the empty
    # queue immediately after the last publisher confirm.
    smoke.until(
        lambda: smoke.queue_counts()["backend.results.1"] == (accepted, 0),
        f"all {accepted} confirmed results visible at capacity",
        timeout=30,
    )
    memory = int(
        smoke.run(
            "exec",
            "-T",
            "rabbitmq",
            "sh",
            "-c",
            "cat /sys/fs/cgroup/memory.current || cat /sys/fs/cgroup/memory/memory.usage_in_bytes",
        )
    )
    # Unmodified entry point must exit on negative confirm before ACK.
    output = smoke.run(
        "run", "--rm", "--no-deps", "-T", "media-worker", check=False, timeout=60
    )
    require(
        "Media worker stopped: NackError" in output, "Missing worker publisher NACK"
    )
    smoke.until(
        lambda: smoke.queue_counts()["media.tasks.1"] == (1, 0),
        "unconfirmed task returned",
    )
    smoke.run("up", "--no-build", "-d", "--no-deps", "media-results")
    smoke.until(
        lambda: smoke.queue_counts()["backend.results.1"] == (0, 0),
        "queued replays consumed",
    )
    after = smoke.state()
    require(
        all(before[k] == after[k] for k in ("submissions", "audit")),
        "Replays modified business state",
    )
    smoke.run("up", "--no-build", "-d", "--no-deps", "media-worker")
    smoke.until(
        lambda: (
            smoke.sql("SELECT count(*) FROM submissions WHERE status='review_required'")
            == 1
        ),
        "retained task applied after recovery",
    )
    return {
        "confirmed": accepted,
        "worker_nack": True,
        "broker_memory_bytes_at_capacity": memory,
    }
