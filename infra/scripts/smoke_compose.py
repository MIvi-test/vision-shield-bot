"""Build and exercise a disposable mock Compose project using only the stdlib."""

import argparse
import http.cookiejar
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]


class SmokeError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeError(message)


class ComposeSmoke:
    def __init__(
        self, work: Path, artifacts: Path, *, panel: bool = False, browser: bool = False
    ):
        self.started_at = str(int(time.time()))
        self.panel = panel
        self.browser = browser
        self.project = f"vision-shield-smoke-{secrets.token_hex(6)}"
        self.artifacts = artifacts / self.project
        self.artifacts.mkdir(parents=True)
        self.env_file = work / "smoke.env"
        compose = (ROOT / "compose.yaml").read_text()
        self.credentials = {
            key: secrets.token_hex(24) for key in re.findall(r"\$\{(\w+):\?", compose)
        }
        if panel:
            self.credentials["PANEL_PASSWORD"] = secrets.token_urlsafe(24)
        self.write_environment()
        override = work / "override.yaml"
        backend_image = f"{self.project}-backend:smoke"
        override.write_text(
            "services:\n"
            + "".join(
                f"  {service}:\n    image: {backend_image}\n"
                for service in ("bot", "migrate", "dispatcher", "notifier")
            )
            + f"  minio:\n    image: {self.project}-minio:smoke\n"
            + f"  storage-init:\n    image: {self.project}-storage-client:smoke\n"
            + "  max-emulator:\n"
            + f"    image: {self.project}-emulator:smoke\n"
            + '    ports: !override ["127.0.0.1::8080"]\n'
            + "  backend:\n"
            + f"    image: {backend_image}\n"
            + '    ports: !override ["127.0.0.1::8000"]\n'
        )
        if panel:
            with override.open("a") as stream:
                stream.write(
                    "  moderator-ui:\n"
                    f"    image: {self.project}-panel:smoke\n"
                    '    ports: !override ["127.0.0.1::8080"]\n'
                )
        # Explicit files and a scrubbed environment isolate this run from .env
        # and shell exports (including COMPOSE_FILE/COMPOSE_PROJECT_NAME).
        interpolation = set(re.findall(r"\$\{(\w+)", compose))
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if key not in interpolation
            and key != "MAX_BOT_TOKEN"
            and not key.startswith("COMPOSE_")
        }
        self.command = [
            "docker",
            "compose",
            "--project-directory",
            str(ROOT),
            "--env-file",
            str(self.env_file),
            "-f",
            str(ROOT / "compose.yaml"),
            "-f",
            str(override),
            "-p",
            self.project,
        ]
        if panel:
            self.command.extend(["--profile", "frontend"])
        self.emulator_url = ""
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.checks: list[str] = []

    def redact(self, value: str) -> str:
        for secret in self.credentials.values():
            value = value.replace(secret, "[REDACTED]")
        return value

    def write_environment(self, campaign: str = "") -> None:
        values = self.credentials | {
            "POSTGRES_USER": "vision_shield",
            "POSTGRES_DB": "vision_shield",
            "MAX_SOURCE_ID": self.project,
            "BACKEND_CAMPAIGN_ID": campaign,
        }
        self.env_file.touch(mode=0o600)
        self.env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in values.items())
        )

    def run(
        self,
        *args: str,
        timeout: int = 180,
        check: bool = True,
        input_text: str | None = None,
    ) -> str:
        command = self.command + list(args)
        try:
            result = subprocess.run(
                command,
                cwd=ROOT,
                env=self.environment,
                capture_output=True,
                text=True,
                timeout=timeout,
                input=input_text,
            )
        except subprocess.TimeoutExpired as exc:
            output = "".join(
                value.decode(errors="replace")
                if isinstance(value, bytes)
                else value or ""
                for value in (exc.stdout, exc.stderr)
            )
            with (self.artifacts / "commands.log").open("a") as stream:
                stream.write(
                    self.redact(f"$ {shlex.join(command)}\n{output}\nTIMEOUT\n")
                )
            raise SmokeError(f"Compose {args[0]} timed out after {timeout}s") from None
        with (self.artifacts / "commands.log").open("a") as stream:
            stream.write(
                self.redact(
                    f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}"
                    f"\nexit={result.returncode}\n"
                )
            )
        if check and result.returncode:
            raise SmokeError(f"Compose {args[0]} failed (exit {result.returncode})")
        return result.stdout.strip()

    def sql(self, query: str) -> Any:
        output = self.run(
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -Atc "$1"',
            "sh",
            query,
            timeout=15,
        )
        return json.loads(output)

    def state(self) -> dict:
        return self.sql(
            "SELECT json_build_object("
            "'submissions', (SELECT coalesce(json_agg(json_build_object("
            "'status', status, 'version', version) ORDER BY created_at, id), '[]') "
            "FROM submissions), "
            "'consents', (SELECT count(*) FROM consents), "
            "'audit', (SELECT count(*) FROM audit_events), "
            "'inbox', (SELECT count(*) FROM max_inbox_events), "
            "'sent', (SELECT count(*) FROM max_inbox_events WHERE state = 'sent'), "
            "'unresolved', (SELECT count(*) FROM max_inbox_events "
            "WHERE state IN ('pending', 'sending', 'unknown')), "
            "'marker', (SELECT max(marker) FROM max_polling_cursors))"
        )

    def api(
        self,
        path: str,
        body: dict | bytes | None = None,
        *,
        mime: str = "application/json",
    ) -> dict:
        request = urllib.request.Request(
            self.emulator_url + path,
            data=json.dumps(body).encode() if isinstance(body, dict) else body,
            headers={
                "X-Emulator-Token": self.credentials["MAX_EMULATOR_MANAGEMENT_TOKEN"],
                "Content-Type": mime,
            },
        )
        with self.http.open(request, timeout=5) as response:
            return json.load(response)

    def send_message(self, **content: Any) -> None:
        self.api(
            "/__test__/events",
            {"events": [{"type": "message_created", "user_id": 2001, **content}]},
        )

    def wait_state(self, versions: list[int], events: int) -> dict:
        deadline = time.monotonic() + 60
        last = None
        while time.monotonic() < deadline:
            last = self.state()
            expected = [{"status": "validating", "version": v} for v in versions]
            if versions == [1] and events == 1:
                expected = [{"status": "awaiting_consent", "version": 1}]
            if (
                last["submissions"] == expected
                and last["sent"] == last["inbox"] == last["marker"] == events
                and last["unresolved"] == 0
            ):
                require(
                    len(self.api("/__test__/outgoing")["messages"]) == events,
                    "Unexpected number of bot replies",
                )
                return last
            time.sleep(0.5)
        raise SmokeError(f"Timed out waiting for submissions/replies: {last}")

    def passed(self, message: str) -> None:
        self.checks.append(message)
        print(f"OK: {message}", flush=True)

    def wait_for_queued_reply(self) -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if (
                self.sql(
                    "SELECT count(*) FROM reply_outbox AS outbox "
                    "JOIN max_inbox_events AS inbox ON inbox.id = outbox.event_id "
                    "WHERE inbox.state = 'pending' AND outbox.published_at IS NOT NULL"
                )
                == 1
            ):
                return
            time.sleep(0.5)
        raise SmokeError("Dispatcher did not confirm the pending reply")

    def ready_reply_queue(self) -> str:
        queues = json.loads(
            self.run(
                "exec",
                "-T",
                "rabbitmq",
                "rabbitmqctl",
                "-q",
                "list_queues",
                "name",
                "durable",
                "messages_ready",
                "messages_unacknowledged",
                "--formatter",
                "json",
                timeout=20,
            )
        )
        require(len(queues) == 1, "Expected one queue in the disposable broker")
        queue = queues[0]
        require(
            queue["durable"]
            and queue["messages_ready"] == 1
            and queue["messages_unacknowledged"] == 0,
            "Expected one ready reply in the durable queue",
        )
        return queue["name"]

    def execute(self) -> None:
        print(f"Project: {self.project}\nArtifacts: {self.artifacts}", flush=True)
        self.run("config", "--quiet")
        print("Building application images", flush=True)
        # S1 stops at validating. Only the S2 smoke consumes media tasks.
        services = ["backend", "bot", "dispatcher", "notifier"]
        images = ["backend", "max-emulator", "minio", "storage-init"]
        if self.panel:
            services.append("moderator-ui")
            images.append("moderator-ui")
        self.run("build", *images, timeout=600)
        print("Starting on empty volumes", flush=True)
        self.run(
            "up",
            "--no-build",
            "-d",
            "--wait",
            "--wait-timeout",
            "180",
            *services,
            timeout=240,
        )
        self.emulator_url = self.url("max-emulator", "8080")
        with self.http.open(
            self.url("backend", "8000") + "/health/live", timeout=5
        ) as response:
            require(json.load(response) == {"status": "ok"}, "Backend liveness failed")
        heads = self.run(
            "exec",
            "-T",
            "backend",
            "alembic",
            "-c",
            "apps/backend/alembic.ini",
            "heads",
        )
        expected_heads = sorted(line.split()[0] for line in heads.splitlines())
        actual_heads = self.sql(
            "SELECT json_agg(version_num ORDER BY version_num) FROM alembic_version"
        )
        require(actual_heads == expected_heads, "Database migrations are not at head")
        self.passed("Images built, services started, migrations at head, HTTP live")

        campaign = self.run(
            "run",
            "--rm",
            "--no-deps",
            "bot",
            "python",
            "apps/backend/manage.py",
            "--slug",
            "compose-smoke",
            "--rules-version",
            "demo-v1",
            "--rules-file",
            "apps/backend/demo-rules.txt",
        )
        campaign_id = str(UUID(campaign.removeprefix("BACKEND_CAMPAIGN_ID=")))
        self.write_environment(campaign_id)
        self.run("up", "--no-build", "-d", "--no-deps", "bot")
        self.api("/__test__/users", {"user_id": 2001})
        photo = self.api(
            "/__test__/files?name=seedling.png",
            (ROOT / "apps/max-emulator/assets/seedling.png").read_bytes(),
            mime="image/png",
        )
        self.send_message(file_id=photo["file_id"])
        before = self.wait_state([1], 1)
        require(
            before["consents"] == 0 and before["audit"] == 1,
            "Consent granted before confirmation",
        )
        self.send_message(text="/agree demo-v1")
        agreed = self.wait_state([2], 2)
        require(
            agreed["consents"] == 1 and agreed["audit"] == 2, "Consent/audit mismatch"
        )
        self.passed(
            "Photo waits for consent; delivered rules and agreement advance submission"
        )

        self.run("stop", "bot")
        self.run("start", "bot")
        self.send_message(file_id=photo["file_id"])
        saved = self.wait_state([2, 1], 3)
        require(
            saved["consents"] == 1 and saved["audit"] == 3,
            "Restart duplicated consent/audit",
        )
        self.passed("Bot restart preserves consent and processes the next photo")

        self.run("stop", "bot")
        # Deliberate replay in our disposable DB, keeping the emulator alive.
        self.run(
            "exec",
            "-T",
            "postgres",
            "sh",
            "-c",
            'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 '
            '-c "UPDATE max_polling_cursors SET marker = 0"',
        )
        self.run("start", "bot")
        require(self.wait_state([2, 1], 3) == saved, "Replay changed database state")
        self.passed(
            "Replaying the same events creates no duplicate submissions or replies"
        )

        self.run("stop", "notifier")
        self.send_message(file_id=photo["file_id"])
        self.wait_for_queued_reply()
        self.run("stop", "bot", "dispatcher")
        queued_state = self.state()
        queue_name = self.ready_reply_queue()
        self.run("stop", "postgres", "rabbitmq")
        self.run("rm", "-f", "postgres", "rabbitmq")
        self.run(
            "up",
            "--no-build",
            "-d",
            "--wait",
            "--wait-timeout",
            "180",
            "postgres",
            "rabbitmq",
            timeout=240,
        )
        require(
            self.state() == queued_state,
            "Replacing database containers lost persisted state",
        )
        require(
            self.ready_reply_queue() == queue_name,
            "Replacing the broker lost the original reply queue",
        )
        self.run("start", "notifier")
        final = self.wait_state([2, 1, 1], 4)
        require(
            final["consents"] == 1 and final["audit"] == 4,
            "Recovery changed consent/audit",
        )
        self.passed(
            "Database and queued reply survive replacement; notifier delivers once"
        )
        if self.panel:
            self.panel_acceptance()

    def panel_acceptance(self) -> None:
        self.panel_url = self.url("moderator-ui", "8080")
        with self.env_file.open("a") as stream:
            stream.write(
                f"BACKEND_ALLOWED_ORIGINS={self.panel_url}\nBACKEND_COOKIE_SECURE=false\n"
            )
        self.run("up", "--no-build", "-d", "--no-deps", "backend")
        self.run(
            "exec",
            "-T",
            "backend",
            "python",
            "apps/backend/create_account.py",
            "--username",
            "smoke-moderator",
            "--password-stdin",
            input_text=self.credentials["PANEL_PASSWORD"] + "\n",
        )
        self.panel_http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        deadline = time.monotonic() + 30
        while True:
            try:
                self.panel_api("/auth/me", expected=401)
                break
            except OSError, SmokeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        self.panel_api("/submissions", expected=401)
        login = self.panel_api(
            "/auth/login",
            {
                "username": "smoke-moderator",
                "password": self.credentials["PANEL_PASSWORD"],
            },
        )
        require(
            self.panel_api("/auth/me") == login, "Session/CSRF did not survive reload"
        )
        page = self.panel_api("/submissions?limit=2")
        require(len(page["items"]) == 2 and page["next_cursor"], "Pagination missing")
        detail = self.panel_api("/submissions/" + page["items"][0]["id"])
        require(
            detail["status"] == "validating"
            and detail["consent"]["rules_version"] == "demo-v1",
            "Panel does not show stored consent/submission",
        )
        require(
            detail["history"][0]["reason_code"] == "PHOTO_RECEIVED", "History missing"
        )
        self.panel_api("/auth/logout", {}, expected=403)
        self.panel_api("/auth/logout", {}, csrf=login["csrf_token"], expected=204)
        self.panel_api("/auth/me", expected=401)
        self.passed(
            "Caddy -> protected API: login, stable session, list, pagination, detail, CSRF and logout"
        )
        if self.browser:
            self.browser_acceptance()

    def panel_api(
        self,
        path: str,
        body: dict | None = None,
        *,
        csrf: str | None = None,
        expected: int = 200,
    ) -> dict:
        headers = {"Origin": self.panel_url, "Content-Type": "application/json"}
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        request = urllib.request.Request(
            self.panel_url + "/api" + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            response = self.panel_http.open(request, timeout=10)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            require(
                response.code == expected,
                f"Unexpected HTTP status at {path.split('?')[0]}: {response.code}",
            )
            require(
                response.headers.get("Cache-Control") == "no-store",
                "Private response may be cached",
            )
            return json.load(response) if response.code != 204 else {}

    def browser_acceptance(
        self, script: str = "sprint_one.cjs", *script_args: str
    ) -> None:
        environment = self.environment | {
            "PANEL_URL": self.panel_url,
            "PANEL_PASSWORD": self.credentials["PANEL_PASSWORD"],
        }
        command = [
            "docker",
            "run",
            "--rm",
            "--init",
            "--network",
            "host",
            "--shm-size",
            "256m",
            "--env",
            "PANEL_URL",
            "--env",
            "PANEL_PASSWORD",
            "-v",
            str(ROOT / "infra/browser") + ":/test:ro",
            "-v",
            str(self.artifacts) + ":/artifacts",
            "mcr.microsoft.com/playwright:v1.58.2-noble@sha256:6446946a1d9fd62d9ae501312a2d76a43ee688542b21622056a372959b65d63d",
            "sh",
            "-c",
            'cp -r /test /tmp/browser && cd /tmp/browser && npm ci --no-audit --no-fund && node "$@"',
            "browser",
            script,
            *script_args,
        ]
        result = subprocess.run(
            command, env=environment, capture_output=True, text=True, timeout=300
        )
        (self.artifacts / "browser.log").write_text(
            self.redact(result.stdout + result.stderr)
        )
        require(
            result.returncode == 0,
            "Browser acceptance failed; see redacted browser.log",
        )
        self.passed(f"Chromium: {script}")

    def url(self, service: str, port: str) -> str:
        address = self.run("port", service, port)
        require(
            bool(re.fullmatch(r"127\.0\.0\.1:\d+", address)),
            "Expected a loopback-only random port",
        )
        return "http://" + address

    def container_exits(self) -> None:
        # A restarted container can look healthy in ps. Keep only lifecycle data.
        result = subprocess.run(
            [
                self.command[0],
                "events",
                "--since",
                self.started_at,
                "--until",
                str(int(time.time())),
                "--filter",
                f"label=com.docker.compose.project={self.project}",
                "--filter",
                "type=container",
                "--filter",
                "event=oom",
                "--filter",
                "event=die",
                "--format",
                "{{.Time}} {{.Actor.Attributes.name}} {{.Action}} {{.Actor.Attributes.exitCode}}",
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        (self.artifacts / "exits.log").write_text(self.redact(result.stdout))

    def diagnostics(self) -> None:
        try:
            self.container_exits()
        except (OSError, subprocess.SubprocessError) as exc:
            (self.artifacts / "exits.log").write_text(type(exc).__name__ + "\n")

        for name, args in (
            ("services.json", ("ps", "-a", "--format", "json")),
            ("services.log", ("logs", "--no-color", "--timestamps", "--tail", "500")),
        ):
            try:
                output = self.run(*args, timeout=30, check=False)
                (self.artifacts / name).write_text(self.redact(output) + "\n")
            except (OSError, subprocess.SubprocessError, SmokeError) as exc:
                (self.artifacts / name).write_text(type(exc).__name__ + "\n")


def interrupted(signum: int, _frame: Any) -> None:
    raise InterruptedError(f"Interrupted by signal {signum}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--artifacts-dir", type=Path, default=ROOT / "tmp" / "compose-smoke"
    )
    parser.add_argument(
        "--sprint-one",
        action="store_true",
        help="Include frontend and protected API acceptance",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Also run the pinned Playwright/Chromium check",
    )
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupted)
    with tempfile.TemporaryDirectory(prefix="vision-shield-smoke-") as directory:
        smoke = ComposeSmoke(
            Path(directory),
            args.artifacts_dir.resolve(),
            panel=args.sprint_one or args.browser,
            browser=args.browser,
        )
        error = ""
        try:
            smoke.execute()
        except (Exception, KeyboardInterrupt) as exc:
            error = smoke.redact(f"{type(exc).__name__}: {exc}")
            print(f"FAILED: {error}", flush=True)
        finally:
            try:
                smoke.diagnostics()
            except (OSError, SmokeError) as exc:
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
                error = error or smoke.redact(
                    f"Cleanup failed: {type(exc).__name__}: {exc}"
                )
            (smoke.artifacts / "result.json").write_text(
                json.dumps(
                    {"project": smoke.project, "checks": smoke.checks, "error": error},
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
