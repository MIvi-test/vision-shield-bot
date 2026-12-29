"""Exercise S2 Backend and the optional browser and media worker in Compose."""

import argparse
import asyncio
import hashlib
import http.cookiejar
import json
import logging
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from textwrap import dedent
from uuid import UUID, uuid5

import pika
from smoke_compose import ROOT, ComposeSmoke, SmokeError, interrupted, require

FIXTURES = ROOT / "tests/fixtures/backend/s2-adapter"
PROCESSES = (
    "backend",
    "bot",
    "dispatcher",
    "notifier",
    "quarantine-fetcher",
    "media-dispatcher",
    "media-results",
    "decision-notifier",
    "publisher",
    "quarantine-gc",
)


class S2BackendSmoke(ComposeSmoke):
    def __init__(
        self,
        work: Path,
        artifacts: Path,
        *,
        media_worker: bool = False,
        browser: bool = False,
    ):
        self.media_worker = media_worker
        self.browser_origin = ""
        super().__init__(work, artifacts, panel=browser, browser=browser)
        self.environment.pop("S2_SMOKE_ORIGINS", None)
        self.report = {"steps": [], "assertions": []}
        if not browser:
            self.credentials["PANEL_PASSWORD"] = secrets.token_urlsafe(24)
        self.write_environment()
        override = work / "override.yaml"
        rows = ["services:"]
        for service in (*PROCESSES, "migrate", "max-emulator", "minio", "storage-init"):
            component = "backend" if service in (*PROCESSES, "migrate") else service
            rows += [f"  {service}:", f"    image: {self.project}-{component}:smoke"]
            if service in {"backend", "max-emulator", "minio"}:
                port = {"backend": 8000, "max-emulator": 8080, "minio": 9000}[service]
                rows += [f'    ports: !override ["127.0.0.1::{port}"]']
            if service == "backend":
                rows += [
                    "    environment:",
                    "      BACKEND_ALLOWED_ORIGINS: ${S2_SMOKE_ORIGINS}",
                ]
        if media_worker:
            rows += ["  media-worker:", f"    image: {self.project}-media-worker:smoke"]
        if browser:
            rows += [
                "  moderator-ui:",
                f"    image: {self.project}-panel:smoke",
                '    ports: !override ["127.0.0.1::8080"]',
            ]
        rows += ["  rabbitmq:", '    ports: !override ["127.0.0.1::5672"]']
        override.write_text("\n".join(rows) + "\n")
        if media_worker:
            self.command.extend(["--profile", "media"])
        self.panel_http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def redact(self, value: str) -> str:
        value = super().redact(value)
        # Emulator file capabilities are ephemeral, but need not enter artifacts.
        value = re.sub(
            r"/(?:fixture-media|uploaded-media)/[^\s\"']+",
            "/emulator-file/[REDACTED]",
            value,
        )
        return re.sub(r"/uploadImage\?[^\s\"']+", "/uploadImage?[REDACTED]", value)

    def write_environment(self, campaign: str = "") -> None:
        super().write_environment(campaign)
        with self.env_file.open("a") as stream:
            stream.write(f"S2_SMOKE_ORIGINS=http://localhost{self.browser_origin}\n")

    def control(self, path: str, body=None, *, method=None):
        headers = {
            "X-Emulator-Token": self.credentials["MAX_EMULATOR_MANAGEMENT_TOKEN"]
        }
        if isinstance(body, bytes):
            data = body
            headers["Content-Type"] = "image/png"
        else:
            data = json.dumps(body).encode() if body is not None else None
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(  # noqa: S310 - Compose loopback address and fixed API paths
            self.emulator_url + "/__test__" + path,
            data=data,
            headers=headers,
            method=method,
        )
        with self.http.open(request, timeout=10) as response:
            return json.load(response)

    def panel_request(self, path: str, body=None, *, csrf=None, expected=200):
        headers = {"Origin": "http://localhost", "Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        request = urllib.request.Request(  # noqa: S310 - Compose loopback address and fixed API paths
            self.panel_url + "/api" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            response = self.panel_http.open(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            require(
                response.code == expected,
                f"Panel {path}: expected {expected}, got {response.code}",
            )
            require(
                response.headers.get("Cache-Control") == "no-store",
                "Private response may be cached",
            )
            if response.headers.get_content_type() == "image/jpeg":
                return response.read()
            return json.load(response)

    def until(self, probe, description: str, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = probe()
            if value:
                return value
            time.sleep(0.5)
        raise SmokeError("Timed out: " + description)

    def send(self, **message):
        return self.control(
            "/events",
            {"events": [{"type": "message_created", "user_id": 2001, **message}]},
        )

    def golden_media(self):
        from backend.media_results import load_validators, validate_result
        from backend.quarantine import object_client

        connection = self.media_connection()
        client = object_client(
            self.url("minio", "9000"),
            "pipeline-media",
            self.credentials["MINIO_MEDIA_PASSWORD"],
        )
        try:
            channel = connection.channel()
            channel.confirm_delivery()
            delivery = self.until(lambda: self.get_task(channel), "media task")
            method, properties, body = delivery
            task = json.loads(body)
            require(
                properties.message_id == task["event_id"], "Media message ID mismatch"
            )
            source = task["payload"]["source"]
            original = client.get_object(Bucket=source["bucket"], Key=source["key"])[
                "Body"
            ]
            try:
                data = original.read()
            finally:
                original.close()
            require(
                data == (FIXTURES / "original.png").read_bytes(),
                "Quarantine does not contain original PNG",
            )
            require(
                hashlib.sha256(data).hexdigest() == source["sha256"],
                "Original digest mismatch",
            )
            clean = (FIXTURES / "sanitized.jpg").read_bytes()
            target = task["payload"]["target"]
            client.put_object(Bucket=target["bucket"], Key=target["key"], Body=clean)
            event = json.loads(
                (
                    ROOT
                    / "packages/contracts/events/examples/media.completed.webp.json"
                ).read_text()
            )
            event.update(
                event_id=str(uuid5(UUID(task["operation_id"]), "media-worker.result")),
                operation_id=task["operation_id"],
                submission_id=task["submission_id"],
                correlation_id=task["submission_id"],
                causation_id=task["event_id"],
            )
            event["payload"]["asset_id"] = task["payload"]["asset_id"]
            event["payload"]["original"].update(
                detected_format="png", width=512, height=512
            )
            event["payload"]["sanitized"].update(
                key=target["key"],
                sha256=hashlib.sha256(clean).hexdigest(),
                size_bytes=len(clean),
                width=512,
                height=512,
            )
            validate_result(json.dumps(event).encode(), load_validators())
            for _ in range(2):
                channel.basic_publish(
                    exchange="vision.results",
                    routing_key="media.completed",
                    body=json.dumps(event).encode(),
                    properties=pika.BasicProperties(
                        delivery_mode=2, message_id=event["event_id"]
                    ),
                    mandatory=True,
                )
            channel.basic_ack(method.delivery_tag)
            return task["submission_id"]
        finally:
            client.close()
            connection.close()

    @staticmethod
    def get_task(channel):
        method, properties, body = channel.basic_get("media.tasks.1", auto_ack=False)
        return (method, properties, body) if method is not None else None

    def execute(self, *, broker_faults=False):
        print(f"Project: {self.project}\nArtifacts: {self.artifacts}", flush=True)
        config = json.loads(self.run("config", "--format", "json"))["services"]
        for name in PROCESSES:
            env = config[name].get("environment", {})
            require(
                "MAX_BOT_TOKEN" not in env, f"Real MAX credential configured in {name}"
            )
            require(
                "MAX_EMULATOR_MANAGEMENT_TOKEN" not in env,
                f"Management credential configured in {name}",
            )
        for name in ("bot", "notifier", "decision-notifier", "publisher"):
            env = config[name]["environment"]
            require(
                env["MAX_MODE"] == "mock"
                and env["BACKEND_RATE_LIMIT_MODE"] == "enforce",
                f"Mode/limiter mismatch: {name}",
            )
        self.passed(
            "Mock Compose: separated credentials, enforced shared Redis, no real MAX token"
        )
        print("Building Backend, S2 emulator and storage images", flush=True)
        images = ["backend", "max-emulator", "minio", "storage-init"]
        if self.media_worker:
            images.append("media-worker")
            worker = config["media-worker"]
            require(
                set(worker["environment"])
                == {"MEDIA_STORAGE_PASSWORD", "MEDIA_BROKER_PASSWORD"}
                and set(worker["networks"]) == {"processing"}
                and worker["read_only"]
                and worker["user"] == "10001:10001",
                "Media worker must use its own roles on the isolated network",
            )
        if self.browser:
            images.append("moderator-ui")
        self.run("build", *images, timeout=900)
        print("Starting isolated S2 Backend processes", flush=True)
        self.run(
            "up", "--no-build", "-d", "--wait", "--wait-timeout", "180", timeout=240
        )
        self.run("run", "--rm", "-T", "--no-deps", "quarantine-gc", "--mode", "dry-run")
        self.emulator_url = self.url("max-emulator", "8080")
        self.panel_url = self.url("backend", "8000")
        campaign = self.run(
            "run",
            "--rm",
            "--no-deps",
            "bot",
            "python",
            "apps/backend/manage.py",
            "--slug",
            "s2-smoke",
            "--rules-version",
            "demo-v1",
            "--rules-file",
            "apps/backend/demo-rules.txt",
        )
        self.write_environment(str(UUID(campaign.removeprefix("BACKEND_CAMPAIGN_ID="))))
        self.run("up", "--no-build", "-d", "--no-deps", "bot")
        if self.browser:
            self.browser_origin = "," + self.url("moderator-ui", "8080")
            self.write_environment(
                str(UUID(campaign.removeprefix("BACKEND_CAMPAIGN_ID=")))
            )
            self.run("up", "--no-build", "-d", "--no-deps", "--wait", "backend")
            self.panel_url = self.url("backend", "8000")
        for role in ("moderator", "organizer"):
            self.run(
                "exec",
                "-T",
                "backend",
                "python",
                "apps/backend/create_account.py",
                "--username",
                f"s2-{role}",
                "--role",
                role,
                "--password-stdin",
                input_text=self.credentials["PANEL_PASSWORD"] + "\n",
            )
        if self.media_worker and self.browser:
            from s2_scenarios import Stack

            asyncio.run(Stack(self, broker_faults=broker_faults).execute(self.report))
        else:
            self.approve()
            if self.media_worker:
                self.check_restart_before_ack()
                self.duplicate()
                self.corrupt()

    def approve(self):
        self.control("/users", {"user_id": 2001})
        self.control("/channels", {"chat_id": -2001, "title": "Synthetic S2 channel"})
        file = self.control(
            "/files?name=original.png", (FIXTURES / "original.png").read_bytes()
        )
        self.send(text="/start")
        self.until(
            lambda: (
                self.sql("SELECT count(*) FROM max_inbox_events WHERE state='sent'")
                == 1
            ),
            "rules reply",
        )
        self.send(text="/agree demo-v1")
        self.until(lambda: self.sql("SELECT count(*) FROM consents") == 1, "consent")
        self.valid_file = file["file_id"]
        self.original_event = self.send(file_id=self.valid_file)["events"][0][
            "event_id"
        ]
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM media_outbox WHERE published_at IS NOT NULL"
                )
                == 1
            ),
            "quarantine and dispatcher",
        )
        self.passed(
            "Container bot/notifier: consent; Fetcher: original in MinIO; dispatcher: confirmed media task"
        )
        submission_id = "" if self.media_worker else self.golden_media()
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM submissions WHERE status='review_required'"
                )
                == 1
            ),
            "review state",
        )
        if self.media_worker:
            submission_id = str(
                UUID(
                    self.sql(
                        "SELECT to_json(id) FROM submissions WHERE status='review_required'"
                    )
                )
            )
        self.panel_request(f"/submissions/{submission_id}/preview", expected=401)
        self.panel_request(
            "/auth/login",
            {
                "username": "s2-organizer",
                "password": self.credentials["PANEL_PASSWORD"],
            },
        )
        denied = self.panel_request(
            f"/submissions/{submission_id}/preview", expected=403
        )
        require(denied["code"] == "forbidden", "Organizer preview access not denied")
        login = self.panel_request(
            "/auth/login",
            {
                "username": "s2-moderator",
                "password": self.credentials["PANEL_PASSWORD"],
            },
        )
        self.csrf = login["csrf_token"]
        detail = self.panel_request(f"/submissions/{submission_id}")
        preview = self.panel_request(f"/submissions/{submission_id}/preview")
        if self.media_worker:
            require(
                preview.startswith(b"\xff\xd8\xff") and preview.endswith(b"\xff\xd9"),
                "Preview is not JPEG",
            )
            require(
                preview != (FIXTURES / "original.png").read_bytes(),
                "Original reached the preview",
            )
        else:
            require(
                preview == (FIXTURES / "sanitized.jpg").read_bytes(),
                "API preview bytes mismatch",
            )
        self.panel_request(
            f"/submissions/{submission_id}/decision",
            {"decision": "approve", "version": detail["version"]},
            expected=403,
        )
        decision = {"decision": "approve", "version": detail["version"]}
        if self.browser:
            api_url = self.panel_url
            self.panel_url = self.browser_origin.removeprefix(",")
            try:
                self.browser_acceptance("sprint_two.cjs")
            finally:
                self.panel_url = api_url
        else:
            result = self.panel_request(
                f"/submissions/{submission_id}/decision",
                decision,
                csrf=login["csrf_token"],
            )
            require(result["status"] == "approved", "Approval failed")
        conflict = self.panel_request(
            f"/submissions/{submission_id}/decision",
            decision,
            csrf=login["csrf_token"],
            expected=409,
        )
        require(conflict["code"] == "version_conflict", "Conflict code mismatch")
        source = (
            "real media-worker" if self.media_worker else "duplicate-safe golden result"
        )
        self.passed(
            f"Container result consumer: {source}; HTTP API: protected JPEG, CSRF, approval and version conflict"
        )
        history = self.until(
            lambda: self.control("/channels/-2001/messages")["messages"],
            "published channel post",
        )
        require(len(history) == 1, "More than one publication")
        # Emulator advertises its internal origin; fetch bytes from inside its network.
        published = self.run(
            "exec",
            "-T",
            "max-emulator",
            "python",
            "-c",
            "import hashlib,sys,urllib.request; print(hashlib.sha256(urllib.request.urlopen(sys.argv[1]).read()).hexdigest())",
            history[0]["body"]["attachments"][0]["payload"]["url"],
        )
        require(
            published == hashlib.sha256(preview).hexdigest(),
            "Published bytes are not the sanitized JPEG",
        )
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM decision_notifications WHERE state='sent'"
                )
                == 1
            ),
            "decision notification",
        )
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM publication_operations WHERE state='sent'"
                )
                == 1
            ),
            "confirmed publication committed before restart",
        )
        self.run("restart", "publisher", "decision-notifier", "media-results")
        self.until(
            lambda: (
                set(PROCESSES)
                <= set(self.run("ps", "--status", "running", "--services").splitlines())
            ),
            "all Backend processes running",
        )
        require(
            len(self.control("/channels/-2001/messages")["messages"]) == 1,
            "Restart duplicated publication",
        )
        require(
            self.sql(
                "SELECT count(*) FROM processed_events WHERE consumer='media-results'"
            )
            == 1,
            "Duplicate result applied twice",
        )
        messages = self.control("/outgoing")["messages"]
        require(
            sum(
                submission_id in (message["body"]["text"] or "")
                and "одобрена" in (message["body"]["text"] or "")
                for message in messages
            )
            == 1,
            "Decision notification duplicated",
        )
        self.passed(
            "Container Publisher/decision notifier: one JPEG post and one notification; restart retains completed operations"
        )

    def media_connection(self):
        logging.getLogger("pika").setLevel(logging.CRITICAL)
        address = self.url("rabbitmq", "5672").removeprefix("http://")
        host, port = address.split(":")
        return pika.BlockingConnection(
            pika.ConnectionParameters(
                host=host,
                port=int(port),
                virtual_host="pipeline",
                credentials=pika.PlainCredentials(
                    "pipeline-media",
                    self.credentials["RABBITMQ_PIPELINE_MEDIA_PASSWORD"],
                ),
                socket_timeout=5,
                stack_timeout=10,
                blocked_connection_timeout=5,
            )
        )

    def publish_saved_result(self, channel):
        channel.basic_publish(
            exchange="vision.results",
            routing_key="media.completed",
            body=json.dumps(self.saved_result).encode(),
            properties=pika.BasicProperties(
                delivery_mode=2,
                message_id=self.saved_result["event_id"],
                content_type="application/json",
            ),
            mandatory=True,
        )

    def replay_result(self):
        before = self.state()
        self.run("stop", "media-results")
        self.until(
            lambda: self.queue_counts().get("backend.results.1") == (0, 0),
            "empty results queue",
        )
        connection = self.media_connection()
        try:
            channel = connection.channel()
            channel.confirm_delivery()
            self.publish_saved_result(channel)
        finally:
            connection.close()
        self.until(
            lambda: self.queue_counts().get("backend.results.1") == (1, 0),
            "saved result queued",
        )
        self.run("up", "--no-build", "-d", "--no-deps", "media-results")
        self.until(
            lambda: self.queue_counts().get("backend.results.1") == (0, 0),
            "saved result consumed",
        )
        after = self.state()
        require(
            before["submissions"] == after["submissions"]
            and before["audit"] == after["audit"],
            "Repeated result modified submission or audit",
        )
        require(
            self.sql(
                "SELECT count(*) FROM processed_events WHERE consumer='media-results'"
            )
            == 2,
            "Repeated result created another event",
        )
        self.passed("Saved media result consumed once without another domain change")

    def queue_counts(self):
        rows = self.run(
            "exec",
            "-T",
            "rabbitmq",
            "rabbitmqctl",
            "-q",
            "list_queues",
            "-p",
            "pipeline",
            "name",
            "messages_ready",
            "messages_unacknowledged",
            timeout=15,
        )
        return {
            fields[0]: (int(fields[1]), int(fields[2]))
            for row in rows.splitlines()
            if len(fields := row.split()) == 3
            and fields[1].isdigit()
            and fields[2].isdigit()
        }

    def check_restart_before_ack(self):
        self.run("stop", "media-worker")
        # First delivery of a new upload, with no writes to the Backend outbox.
        self.review_bytes = (FIXTURES / "sanitized.jpg").read_bytes()
        self.review_file = self.control("/files?name=second.jpg", self.review_bytes)[
            "file_id"
        ]
        self.send(file_id=self.review_file)
        self.until(
            lambda: self.queue_counts().get("media.tasks.1") == (1, 0),
            "first delivery of the second photo",
        )
        code = dedent("""
            import os
            import sys
            sys.path.insert(0, "/app/apps/media-worker")
            import worker

            publish = worker.publish

            def stop_after_confirm(channel, exchange, key, body, message_id=None):
                publish(channel, exchange, key, body, message_id)
                if key == "media.completed":
                    import json
                    print("Confirmed result before stopping worker", flush=True)
                    print(json.dumps(body),flush=True)
                    os._exit(73)

            worker.publish = stop_after_confirm
            worker.main()
        """)
        output = self.run(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "media-worker",
            "python",
            "-c",
            code,
            check=False,
            timeout=60,
        )
        require(
            "Confirmed result before stopping worker" in output,
            "Worker did not reach confirm",
        )
        self.until(
            lambda: self.queue_counts().get("media.tasks.1") == (1, 0),
            "RabbitMQ returned delivery after worker stopped before ACK",
        )
        self.saved_result = json.loads(output.splitlines()[-1])
        self.review_id = str(UUID(self.saved_result["submission_id"]))
        self.until(
            lambda: (
                self.panel_request(f"/submissions/{self.review_id}")["status"]
                == "review_required"
            ),
            "confirmed result applied before redelivery",
        )
        self.run("up", "--no-build", "-d", "--no-deps", "media-worker")

        def settled():
            counts = self.queue_counts()
            return all(
                counts.get(queue) == (0, 0)
                for queue in ("media.tasks.1", "backend.results.1")
            )

        self.until(settled, "redelivered media task and duplicate result consumed")
        require(
            self.sql(
                "SELECT count(*) FROM processed_events WHERE consumer='media-results'"
            )
            == 2
            and self.sql(
                "SELECT count(*) FROM audit_events WHERE reason_code='MEDIA_COMPLETED'"
            )
            == 2,
            "Media restart reapplied the result",
        )
        self.passed(
            "Real media-worker: RabbitMQ redelivery after confirm and before ACK"
        )

    def duplicate(self):
        path = f"/submissions/{self.review_id}"
        original = self.panel_request(path)
        require(
            original["status"] == "review_required", "First upload is not reviewable"
        )
        new_file = self.control("/files?name=copy.jpg", self.review_bytes)["file_id"]
        require(new_file != self.review_file, "Emulator reused a file ID")
        self.send(file_id=new_file)
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM audit_events WHERE reason_code='DUPLICATE'"
                )
                == 1
            ),
            "duplicate",
        )
        require(
            self.sql("SELECT count(*) FROM media_outbox") == 2,
            "Duplicate reached Media",
        )

        require(self.panel_request(path) == original, "Duplicate changed original")
        return {"distinct_file_ids": True, "original_reviewable": True}

    def corrupt(self):
        malformed = self.control("/files?name=broken.png", b"\x89PNG\r\n\x1a\n")
        self.send(file_id=malformed["file_id"])
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(DISTINCT reason_code) FROM audit_events "
                    "WHERE reason_code IN ('DUPLICATE', 'CORRUPTED_IMAGE')"
                )
                == 2
            ),
            "duplicate and corrupt photo rejection",
        )
        submission = UUID(
            self.sql(
                "SELECT to_json(submission_id) FROM audit_events WHERE reason_code='CORRUPTED_IMAGE'"
            )
        )
        path = f"/submissions/{submission}"
        detail = self.panel_request(path)
        require(detail["status"] == "rejected", "Broken photo was not rejected")
        self.panel_request(path + "/preview", expected=404)
        conflict = self.panel_request(
            path + "/decision",
            {"decision": "approve", "version": detail["version"]},
            csrf=self.csrf,
            expected=409,
        )
        require(conflict["code"] == "invalid_state", "Technical refusal was bypassed")
        require(
            self.sql("SELECT count(*) FROM publication_operations") == 1
            and self.sql("SELECT count(*) FROM media_outbox") == 3,
            "Rejected submission entered publication or duplicate reached Media",
        )
        require(
            len(self.control("/channels/-2001/messages")["messages"]) == 1,
            "Rejected photo created a post",
        )
        self.passed(
            "Real media-worker: corrupt PNG rejected; duplicate stopped by Fetcher"
        )

    def browser_rejection(self):
        api_url = self.panel_url
        self.panel_url = self.browser_origin.removeprefix(",")
        try:
            self.browser_acceptance("sprint_two.cjs", "--reject")
        finally:
            self.panel_url = api_url
        require(
            self.panel_request(f"/submissions/{self.review_id}")["status"]
            == "rejected",
            "Original photo was not rejected",
        )
        self.until(
            lambda: (
                self.sql(
                    "SELECT count(*) FROM audit_events WHERE reason_code='MODERATOR_REJECTED_OTHER' AND internal_comment='Синтетическое примечание'"
                )
                == 1
            ),
            "manual rejection",
        )
        require(
            self.sql("SELECT count(*) FROM publication_operations") == 1,
            "Manually rejected photo created a publication",
        )
        self.passed(
            "Chromium: other rejection with explanation through real media-worker"
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--media-worker", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--broker-faults", action="store_true")
    args = parser.parse_args()
    if args.broker_faults and not (args.browser and args.media_worker):
        parser.error("--broker-faults requires --browser and --media-worker")
    sys.path[:0] = [
        str(ROOT),
        str(ROOT / "apps/backend"),
        str(ROOT / "apps/max-emulator"),
    ]
    signal.signal(signal.SIGTERM, interrupted)
    work_root = ROOT / "tmp/s2-backend-smoke"
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="work-", dir=work_root) as work:
        smoke = S2BackendSmoke(
            Path(work),
            work_root,
            media_worker=args.media_worker,
            browser=args.browser,
        )
        error = ""
        try:
            smoke.execute(broker_faults=args.broker_faults)
        except (Exception, KeyboardInterrupt) as exc:
            error = smoke.redact(f"{type(exc).__name__}: {exc}")
            print("FAILED: " + error, flush=True)
        finally:
            try:
                smoke.diagnostics()
            except (OSError, subprocess.SubprocessError, SmokeError) as exc:
                error = error or smoke.redact(f"Diagnostics failed: {exc}")
            try:
                smoke.run(
                    "down",
                    "--volumes",
                    "--remove-orphans",
                    "--timeout",
                    "30",
                    timeout=120,
                )
            except (OSError, subprocess.SubprocessError, SmokeError) as exc:
                error = error or smoke.redact(f"Cleanup failed: {exc}")
            images = [
                f"{smoke.project}-{component}:smoke"
                for component in ("backend", "max-emulator", "minio", "storage-init")
            ]
            if args.media_worker:
                images.append(f"{smoke.project}-media-worker:smoke")
            if args.browser:
                images.append(f"{smoke.project}-panel:smoke")
            subprocess.run(  # noqa: S603 - fixed Docker command and disposable image names
                [smoke.command[0], "image", "rm", *images],
                check=False,
                capture_output=True,
            )
            (smoke.artifacts / "result.json").write_text(
                json.dumps(
                    {
                        "project": smoke.project,
                        "checks": smoke.checks,
                        "scenarios": smoke.report,
                        "error": error,
                    },
                    indent=2,
                )
                + "\n"
            )
        print(
            f"{'FAILED' if error else 'PASSED'}; artifacts: {smoke.artifacts}",
            flush=True,
        )
        return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
