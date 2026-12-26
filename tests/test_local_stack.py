"""Local development setup must preserve credentials, data and source boundaries."""

import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import local_stack
import pytest
import setup_env
from emulator_state import State


@pytest.fixture
def checkout(tmp_path: Path):
    template = (setup_env.ROOT / ".env.example").read_text()
    (tmp_path / ".env.example").write_text(template)
    return tmp_path


def test_new_env_fills_local_secrets_once(checkout):
    setup_env.setup_env(checkout)
    path = checkout / ".env"
    first = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    fields = setup_env.assignments(path.read_text().splitlines())
    required = set(
        re.findall(r"\$\{(\w+):\?", (setup_env.ROOT / "compose.yaml").read_text())
    )
    passwords = {fields[key][1] for key in required | {"LOCAL_PANEL_PASSWORD"}}
    assert len(passwords) == len(required) + 1
    assert all(re.fullmatch("[0-9a-f]{48}", value) for value in passwords)
    assert fields["MAX_MODE"][1] == "mock" and not fields["MAX_BOT_TOKEN"][1]
    assert not fields["BACKEND_TEST_DATABASE_URL"][1]
    setup_env.setup_env(checkout)
    assert path.read_bytes() == first


def test_existing_env_preserves_custom_settings_and_fills_blanks(checkout):
    path = checkout / ".env"
    existing = (
        "# keep this\n"
        f"POSTGRES_PASSWORD={secrets.token_hex(24)}\n"
        f"MAX_BOT_TOKEN={secrets.token_hex(24)}\n"
        "export PANEL_PORT=8500\nCUSTOM=left=right\n"
    )
    path.write_text(existing + 'REDIS_PASSWORD="" # local\nMINIO_API_PASSWORD=\n')
    setup_env.setup_env(checkout)
    assert path.read_text().startswith(existing)
    assert re.search(r"REDIS_PASSWORD=[0-9a-f]{48} # local", path.read_text())
    assert re.search(r"MINIO_API_PASSWORD=[0-9a-f]{48}", path.read_text())
    assert path.read_text().count("PANEL_PORT=") == 1
    assert "MAX_EMULATOR_MANAGEMENT_TOKEN=" in path.read_text()
    fields = setup_env.assignments(path.read_text().splitlines())
    assert fields["GC_MODE"][1] == "dry-run"
    assert fields["POSTGRES_GC_PASSWORD"][1] != fields["MINIO_GC_PASSWORD"][1]


def test_ambiguous_env_not_rewritten(checkout):
    path = checkout / ".env"
    initial = "POSTGRES_PASSWORD=\nPOSTGRES_PASSWORD=\n"
    path.write_text(initial)
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD"):
        setup_env.setup_env(checkout)
    assert path.read_text() == initial


def test_panel_password_excludes_quotes_and_comments(checkout, monkeypatch):
    monkeypatch.setattr(local_stack, "ROOT", checkout)
    path = checkout / ".env"
    password = secrets.token_hex(24)
    path.write_text(
        f'LOCAL_PANEL_PASSWORD="{password}" # keep\n'
        "BACKEND_PUBLICATION_CHAT_ID=-2050 # demo\n"
    )
    setup_env.setup_env(checkout)
    assert local_stack.panel_password() == password


def test_generation_tracks_history():
    state = State()
    first = state.summary()["history_id"]
    assert state.summary()["history_id"] == first
    state.reset()
    assert state.summary()["history_id"] != first
    assert State().summary()["history_id"] != first


def test_only_infra_exposes_loopback_ports(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs["input"]))
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(local_stack.subprocess, "run", run)
    local_stack.compose("up")
    local_stack.compose("up", publish=True)
    assert calls[0][1] is None
    assert "media" in calls[0][0] and "frontend" in calls[0][0]
    ports = json.loads(calls[1][1])["services"]
    assert ports.keys() == local_stack.INFRA.keys()
    for service in ports.values():
        assert service["ports"][0].startswith("127.0.0.1:")


def test_start_orders_initialization_and_shares_generation(checkout, monkeypatch):
    setup_env.setup_env(checkout)
    monkeypatch.setattr(local_stack, "ROOT", checkout)
    calls = []
    campaign = str(uuid4())

    def compose(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "config":
            return json.dumps(
                {
                    "services": {
                        "publisher": {
                            "environment": {"BACKEND_PUBLICATION_CHAT_ID": "-2050"}
                        },
                        "bot": {
                            "environment": {
                                "MAX_MODE": "mock",
                                "MAX_SOURCE_ID": "test",
                                "BACKEND_CAMPAIGN_ID": "",
                            }
                        },
                        "max-emulator": {
                            "environment": {
                                "MAX_EMULATOR_MANAGEMENT_TOKEN": secrets.token_hex()
                            }
                        },
                    }
                }
            )
        if "SELECT id FROM campaigns" in kwargs.get("stdin", ""):
            return ""
        if "apps/backend/manage.py" in args:
            return f"BACKEND_CAMPAIGN_ID={campaign}"
        return "0"

    monkeypatch.setattr(local_stack, "compose", compose)

    def management(address, token, path, body=None):
        if path == "state":
            return {"history_id": "generation"}
        assert path == "channels" and body is None
        return {"channels": [{"chat_id": -2050}]}

    monkeypatch.setattr(local_stack, "management", management)
    local_stack.start_stack()
    commands = [args[0] for args, _ in calls]
    assert commands.index("stop") < commands.index("up")
    assert any(args[0] == "build" and "media-worker" in args for args, _ in calls)
    assert ("stop", *local_stack.CONSUMERS) in [args for args, _ in calls]
    provision = next(i for i, (args, _) in enumerate(calls) if "gc-db-init" in args)
    assert (
        commands.index("up")
        < provision
        < next(
            i
            for i, (args, _) in enumerate(calls)
            if args[0] == "up" and "quarantine-gc" in args
        )
    )
    [(args, kwargs)] = [
        (args, kwargs) for args, kwargs in calls if "overrides" in kwargs
    ]
    assert set(local_stack.CONSUMERS).issubset(args)
    assert kwargs["overrides"] == {
        "MAX_SOURCE_ID": "test-generation",
        "BACKEND_CAMPAIGN_ID": campaign,
    }
    [(args, kwargs)] = [
        (args, kwargs) for args, kwargs in calls if "--password-stdin" in args
    ]
    assert kwargs["stdin"].strip() not in args


def test_reuse_configured_campaign_and_moderator(monkeypatch):
    known = str(uuid4())
    monkeypatch.setattr(
        local_stack,
        "sql",
        lambda query, value="": known if "SELECT id" in query else "1",
    )
    monkeypatch.setattr(
        local_stack,
        "compose",
        lambda *args, **kwargs: pytest.fail("unwanted provisioning"),
    )
    assert local_stack.prepare_backend("", secrets.token_hex(24)) == known
    assert local_stack.prepare_backend(known, secrets.token_hex(24)) == known


def test_backend_lookups_pass_values_separately(monkeypatch):
    calls = []

    def compose(*args, stdin, capture):
        calls.append((args, stdin))
        return "1"

    monkeypatch.setattr(local_stack, "compose", compose)
    campaign = str(uuid4())
    local_stack.prepare_backend(campaign, secrets.token_hex(24))
    assert [args[-1] for args, _ in calls] == [campaign, local_stack.ACCOUNT]
    for args, statement in calls:
        assert args[-1] not in statement and ":'value'" in statement
        assert "value=$1" in args[-3]


def test_compose_separates_mock_and_polling(checkout):
    docker = shutil.which("docker")
    if (
        not docker
        or subprocess.run(  # noqa: S603 - fixed Docker version probe
            [docker, "compose", "version"], capture_output=True
        ).returncode
    ):
        pytest.skip("Compose is optional for local Python tests")
    setup_env.setup_env(checkout)
    env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    env.update(
        MAX_BOT_TOKEN=secrets.token_hex(24),
        MAX_SOURCE_ID="test-source",
        BACKEND_CAMPAIGN_ID=str(uuid4()),
        BACKEND_ATTACHMENT_HOSTS="download.invalid",
        BACKEND_MAX_UPLOAD_HOSTS="upload.invalid",
    )
    command = [
        docker,
        "compose",
        "--env-file",
        str(checkout / ".env"),
        "-f",
        "compose.yaml",
        "--profile",
        "media",
    ]

    def render():
        return subprocess.run(  # noqa: S603 - fixed Compose config command
            [*command, "config", "--format", "json"],
            cwd=setup_env.ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

    mock = json.loads(render().stdout)["services"]
    assert "media-worker" in local_stack.CONSUMERS
    assert set(local_stack.CONSUMERS) <= mock.keys()
    assert set(mock["media-worker"]["networks"]) == {"processing"}
    assert mock["quarantine-gc"]["command"][-1] == "dry-run"
    assert mock["publisher"]["environment"]["BACKEND_PUBLICATION_CHAT_ID"] == "-2001"
    assert env["MAX_BOT_TOKEN"] not in json.dumps(mock)
    command.extend(["-f", "compose.s2-backend.yaml"])
    # The mock channel must never be the fallback destination for a real bot.
    missing = render()
    assert missing.returncode and "BACKEND_PUBLICATION_CHAT_ID" in missing.stderr
    env["BACKEND_PUBLICATION_CHAT_ID"] = "-3001"
    polling = json.loads(render().stdout)["services"]
    assert "max-emulator" not in polling
    for service in (
        "bot",
        "dispatcher",
        "notifier",
        "quarantine-fetcher",
        "decision-notifier",
        "publisher",
    ):
        assert mock[service]["environment"]["MAX_MODE"] == "mock"
        assert mock[service]["environment"]["MAX_SOURCE_ID"] == "test-source"
        settings = polling[service]["environment"]
        assert settings["MAX_MODE"] == "polling"
        assert "MAX_EMULATOR_TOKEN" not in settings
        assert "MAX_API_BASE_URL" not in settings
