"""One local mock stack. Keep the emulator generation and inbox cursor together."""

import argparse
import json
import os
import re
import subprocess
import sys
from http.client import HTTPConnection
from uuid import UUID

from setup_env import ROOT, assignments, setup_env

CONSUMERS = (
    "media-worker",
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
INFRA = {"postgres": 5432, "rabbitmq": 5672, "redis": 6379, "minio": 9000}
ACCOUNT = "local-moderator"


def compose(
    *args: str, capture=False, stdin=None, overrides=None, publish=False
) -> str:
    command = [
        "docker",
        "compose",
        "--env-file",
        ".env",
        "-f",
        "compose.yaml",
        "--profile",
        "frontend",
        "--profile",
        "media",
    ]
    if publish:
        # Only the host development mode needs database and broker ports.
        command.extend(["-f", "-"])
        stdin = json.dumps(
            {
                "services": {
                    name: {
                        "ports": [
                            f"127.0.0.1:${{LOCAL_{name.upper()}_PORT:-{port}}}:{port}"
                        ]
                    }
                    for name, port in INFRA.items()
                }
            }
        )
    result = subprocess.run(  # noqa: S603 - fixed Compose subcommands, no shell
        [*command, *args],
        cwd=ROOT,
        env=os.environ | (overrides or {}),
        check=True,
        text=True,
        input=stdin,
        stdout=subprocess.PIPE if capture else None,
    )
    return (result.stdout or "").strip()


def endpoint(service, port):
    return compose("port", service, str(port), capture=True)


def management(address, token, path, body=None):
    connection = HTTPConnection(address, timeout=10)
    try:
        connection.request(
            "GET" if body is None else "POST",
            "/__test__/" + path,
            body=json.dumps(body) if body is not None else None,
            headers={"X-Emulator-Token": token, "Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status not in (200, 201):
            raise RuntimeError(
                f"Эмулятор не принял запрос {path} (HTTP {response.status})"
            )
        return json.load(response)
    finally:
        connection.close()


def sql(statement, value=""):
    return compose(
        "exec",
        "-T",
        "postgres",
        "sh",
        "-ec",
        'exec psql -XAt -v ON_ERROR_STOP=1 -v "value=$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
        "sh",
        value,
        stdin=statement,
        capture=True,
    )


def prepare_backend(campaign, password):
    if campaign:
        campaign = str(UUID(campaign))
        if sql("SELECT count(*) FROM campaigns WHERE id = :'value'", campaign) != "1":
            raise ValueError("Кампания BACKEND_CAMPAIGN_ID отсутствует в локальной БД")
    else:
        # register_campaign also changes the active rules version. Never
        # roll back an existing local campaign on a subsequent make up.
        campaign = sql("SELECT id FROM campaigns WHERE slug = 'local-demo'")
    if not campaign:
        output = compose(
            "exec",
            "-T",
            "backend",
            "python",
            "apps/backend/manage.py",
            "--slug",
            "local-demo",
            "--rules-version",
            "demo-v1",
            "--rules-file",
            "apps/backend/demo-rules.txt",
            capture=True,
        )
        campaign = str(UUID(output.removeprefix("BACKEND_CAMPAIGN_ID=")))
    if (
        sql("SELECT count(*) FROM panel_accounts WHERE username = :'value'", ACCOUNT)
        == "0"
    ):
        compose(
            "exec",
            "-T",
            "backend",
            "python",
            "apps/backend/create_account.py",
            "--username",
            ACCOUNT,
            "--password-stdin",
            stdin=password + "\n",
        )
    return campaign


def start_infra():
    compose("build", "minio", "storage-init")
    compose("stop", *CONSUMERS, "backend", "moderator-ui", "max-emulator")
    compose("up", "-d", "--wait", "--no-build", *INFRA, publish=True)
    for service in ("storage-init", "rabbitmq-init"):
        compose("run", "--rm", "-T", "--no-deps", service)
    for name, port in INFRA.items():
        print(f"{name}: {endpoint(name, port)}")


def panel_password():
    local = assignments((ROOT / ".env").read_text(encoding="utf-8").splitlines())
    raw = local["LOCAL_PANEL_PASSWORD"][1]
    if raw.startswith(('"', "'")):
        end = raw.rfind(raw[0])
        if end == 0:
            raise ValueError("Незакрытые кавычки у LOCAL_PANEL_PASSWORD")
        return raw[1:end]
    return re.split(r"\s+#", raw, maxsplit=1)[0].rstrip()


def start_stack():
    password = panel_password()
    services = json.loads(compose("config", "--format", "json", capture=True))[
        "services"
    ]
    channel = int(services["publisher"]["environment"]["BACKEND_PUBLICATION_CHAT_ID"])
    if not -(2**63) <= channel < 0:
        raise ValueError("BACKEND_PUBLICATION_CHAT_ID должен быть отрицательным")
    bot = services["bot"]["environment"]
    if bot["MAX_MODE"] != "mock":
        raise ValueError("Локальная инициализация разрешена только в режиме mock")
    compose(
        "build",
        "media-worker",
        "backend",
        "max-emulator",
        "moderator-ui",
        "minio",
        "storage-init",
    )
    # Stop every reader of the source before Compose can replace the emulator.
    compose("stop", *CONSUMERS)
    compose(
        "up",
        "-d",
        "--wait",
        "--no-build",
        "backend",
        "max-emulator",
        "moderator-ui",
        "rabbitmq",
        "redis",
    )
    compose("run", "--rm", "-T", "--no-deps", "rabbitmq-init")
    compose("run", "--rm", "-T", "--no-deps", "gc-db-init")
    campaign = prepare_backend(bot["BACKEND_CAMPAIGN_ID"], password)
    address = endpoint("max-emulator", 8080)
    token = services["max-emulator"]["environment"]["MAX_EMULATOR_MANAGEMENT_TOKEN"]
    generation = management(address, token, "state")["history_id"]
    source = f"{bot['MAX_SOURCE_ID']}-{generation}"
    if len(source) > 128:
        raise ValueError("Сократите префикс MAX_SOURCE_ID до 95 символов")
    channels = management(address, token, "channels")["channels"]
    if not any(item["chat_id"] == channel for item in channels):
        management(
            address, token, "channels", {"chat_id": channel, "title": "Local demo"}
        )
    pending = sql(
        "SELECT count(*) FROM max_inbox_events WHERE state IN ('pending','sending','unknown')"
    )
    if pending != "0":
        print(
            f"Незавершённых ответов в БД — {pending}. Проверьте источники по docs/operations.md."
        )
    compose(
        "up",
        "-d",
        "--no-build",
        "--wait",
        "--no-deps",
        *CONSUMERS,
        overrides={
            "MAX_SOURCE_ID": source,
            "BACKEND_CAMPAIGN_ID": campaign,
        },
    )
    print(
        f"Панель http://{endpoint('moderator-ui', 8080)} — {ACCOUNT}, пароль в .env (LOCAL_PANEL_PASSWORD)"
    )
    print(f"Backend http://{endpoint('backend', 8000)}/health/live")
    print(f"MAX http://{address}/docs — канал {channel}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("up", "infra", "down", "restart", "clean", "logs")
    )
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    if args.action == "clean" and not args.confirm:
        parser.error("Удаление томов требует --confirm")
    if args.action in ("up", "restart", "infra"):
        setup_env()
    if args.action in ("down", "restart", "clean"):
        compose("down", *(["--volumes"] if args.action == "clean" else []))
    if args.action == "logs":
        compose("logs", "--tail", "100", "--follow")
    elif args.action == "infra":
        start_infra()
    elif args.action in ("up", "restart"):
        start_stack()


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(f"Ошибка Docker Compose (код {exc.returncode})")
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
