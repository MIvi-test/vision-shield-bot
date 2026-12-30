"""S2-15 acceptance. Real loopback for the SDK and faults, controlled failures for cleanup."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from infra.scenario_runner import engine
from infra.scenario_runner.cli import main
from infra.scenario_runner.emulator import Emulator, Violation, initial_state
from infra.scenario_runner.loader import (
    DEFAULT_FILES,
    MAX_YAML,
    Invalid,
    load,
    parse_yaml,
)

EXAMPLES = Path(__file__).parent / "scenarios/max/regression"
HISTORY = EXAMPLES / "EMU-01.yaml"
COUNTER = {"observation": "state.users", "op": "eq", "value": 1}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def write(tmp_path, steps, assertions=None, timeout=5000):
    scenario = {
        "version": 1,
        "id": "EMU-90",
        "description": "Test",
        "target": "emulator",
        "timeout_ms": timeout,
        "setup": {"user_id": 2001, "channel_id": -5001, "fixtures": []},
        "steps": steps,
        "assertions": assertions or [COUNTER],
    }
    path = tmp_path / "test.yaml"
    path.write_text(yaml.safe_dump(scenario))
    return path


def test_minimal_snapshot_and_optional_seed():
    plan = load(HISTORY)
    assert "seed" not in plan.scenario
    assert plan.snapshot == {
        "scenario_sha256": hashlib.sha256(HISTORY.read_bytes()).hexdigest(),
        "fixtures": {
            "seedling.png": hashlib.sha256(
                (DEFAULT_FILES / "seedling.png").read_bytes()
            ).hexdigest()
        },
    }
    assert parse_yaml(HISTORY.read_bytes() + b"seed: 42\n")["seed"] == 42
    assert main(["validate", str(EXAMPLES)]) == 0


@pytest.mark.parametrize(
    "extra",
    [
        b"seed: x\n",
        b"seed: 1\nseed: 2\n",
        b"seed: &test 42\n",
        b"seed: !!int 42\n",
        b"seed: " + b"[" * 18 + b"]" * 18,
        b"#" * MAX_YAML,
    ],
)
def test_bad_yaml(extra):
    with pytest.raises(Invalid):
        parse_yaml(HISTORY.read_bytes() + extra)


@pytest.mark.parametrize(
    "step",
    [
        {"action": "execute_shell"},
        {"action": "send_text", "params": {"text": False}},
        {"action": "send_text", "params": {"text": "ok", "unknown": 1}},
        {"action": "send_photo", "params": {"fixture": "other.png"}},
        {"action": "decide"},
        {"action": "replay_event", "params": {"ref": "unknown"}},
        {"action": "observe", "params": {"observation": "secret.value"}},
        {
            "action": "install_fault",
            "params": {"id": "a", "phase": "no", "action": {"type": "delay"}},
        },
        {"finish_if": {**COUNTER, "value": True}},
        {"parallel": [{"action": "read_history"}] * 9, "timeout_ms": 100},
        {
            "parallel": [
                {"action": "send_text", "params": {"text": "abc", "ref": "a"}},
                {"action": "replay_event", "params": {"ref": "a"}},
            ],
            "timeout_ms": 100,
        },
    ],
)
def test_invalid_last_step_before_server(tmp_path, monkeypatch, step):
    server = Mock(side_effect=AssertionError)
    monkeypatch.setattr(engine, "local_emulator", server)
    path = write(tmp_path, [{"action": "send_text", "params": {"text": "start"}}, step])
    assert main(["run", str(path)]) == 2
    server.assert_not_called()


@pytest.mark.parametrize("change", ["scenario", "fixture", "missing", "symlink"])
def test_snapshot_mismatch_before_server(tmp_path, monkeypatch, change):
    server = Mock(side_effect=AssertionError)
    monkeypatch.setattr(engine, "local_emulator", server)
    path = tmp_path / "case.yaml"
    path.write_bytes(HISTORY.read_bytes())
    fixture = tmp_path / "seedling.png"
    fixture.write_bytes(b"first")
    report = tmp_path / "result.json"
    report.write_text(
        json.dumps({"snapshot": load(path, tmp_path).snapshot, "exit_code": 0})
    )
    if change == "scenario":
        path.write_bytes(path.read_bytes() + b"# edited\n")
    elif change == "fixture":
        fixture.write_bytes(b"second")
    else:
        fixture.unlink()
        if change == "symlink":
            fixture.symlink_to(HISTORY)
    assert main(["replay", str(report), str(path), "--fixtures", str(tmp_path)]) == 2
    server.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("problem", ["assertion", "wait", "deadline", "cleanup"])
async def test_failure_retained_on_cleanup_error(tmp_path, monkeypatch, problem):
    adapter = AsyncMock()
    adapter.checkpoint.return_value = {}
    adapter.observe.return_value = 1
    adapter.effects.return_value = {}

    @asynccontextmanager
    async def broken(plan):
        yield adapter
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(engine, "local_emulator", broken)
    false = {**COUNTER, "value": 2}
    wait = {"wait_for": false, "timeout_ms": 20 if problem == "wait" else 2000}
    steps = [wait] if problem in {"wait", "deadline"} else [{"action": "read_history"}]
    path = write(
        tmp_path,
        steps,
        [false if problem == "assertion" else COUNTER],
        20 if problem == "deadline" else 2000,
    )
    report = await engine.run(load(path))
    assert report["cleanup_error"] == "RuntimeError"
    assert "private diagnostic" not in json.dumps(report)
    assert (
        report["exit_code"]
        == {"assertion": 1, "wait": 4, "deadline": 4, "cleanup": 5}[problem]
    )
    if problem == "assertion":
        assert report["assertions"][0]["actual"] == 1
    if problem == "deadline":
        assert report["steps"][0]["status"] == "cancelled"


@pytest.mark.anyio
@pytest.mark.parametrize("early", [True, False])
async def test_parallel_stop_and_timeout_cancel_siblings(tmp_path, monkeypatch, early):
    adapter = AsyncMock()
    adapter.checkpoint.return_value = {}
    adapter.observe.return_value = 1
    adapter.effects.return_value = {}
    cancelled = asyncio.Event()

    async def slow(*args):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    adapter.action.side_effect = slow

    @asynccontextmanager
    async def fake(plan):
        yield adapter

    monkeypatch.setattr(engine, "local_emulator", fake)
    path = write(
        tmp_path,
        [
            {
                "parallel": [
                    {"action": "read_history"},
                    {"finish_if": {**COUNTER, "value": 1 if early else 2}},
                ],
                "timeout_ms": 50,
            },
            {"action": "read_history"},
        ],
    )
    report = await engine.run(load(path))
    assert cancelled.is_set()
    assert len(report["steps"]) == 1
    assert report["exit_code"] == (0 if early else 4)
    if early:
        assert report["assertions"][0]["passed"]


def test_local_suite_and_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("MAX_EMULATOR_LOAD_PROFILE", "1")
    monkeypatch.setenv("MAX_EMULATOR_PROFILE", str(tmp_path / "missing.yaml"))
    first = tmp_path / "first"
    assert main(["run", str(EXAMPLES), "--output", str(first)]) == 0
    reports = sorted(first.glob("*.json"))
    assert len(reports) == 3
    for report in reports:
        data = json.loads(report.read_text())
        assert data["cleanup"] == "passed"
        assert data["initialization"] == "setup"
        state = data["snapshot"]["state"]
        assert (
            state["files"][0]["sha256"] == data["snapshot"]["fixtures"]["seedling.png"]
        )
        assert state["channel"]["owner_id"] == state["user_id"]
        assert not any(
            key in report.read_text()
            for key in ["127.0.0.1", "/uploaded-media/", "token", "Authorization"]
        )
        if data["id"] == "EMU-01":
            assert [step["posts"] for step in data["steps"]] == [0, 1, 1, 0, 0]
        if data["id"] == "EMU-02":
            assert data["effects"]["events"] == 2
            assert data["effects"]["marker"] == 3
        if data["id"] == "EMU-03":
            assert [
                (s["response"], s["posts"]) for s in data["steps"] if "response" in s
            ] == [("timeout", 0), ("timeout", 1)]
        replay = tmp_path / "replay" / data["id"]
        assert (
            main(
                [
                    "replay",
                    str(report),
                    str(EXAMPLES / (data["id"] + ".yaml")),
                    "--output",
                    str(replay),
                ]
            )
            == 0
        )
        second = json.loads(next(replay.glob("*.json")).read_text())
        assert second["run_id"] != data["run_id"] and second["replay_match"]
        assert second["initialization"] == "restore"
        assert second["snapshot"] == data["snapshot"]


@pytest.mark.anyio
async def test_unexpected_post_visible_after_timeout(tmp_path):
    raw = (EXAMPLES / "EMU-03.yaml").read_text()
    path = tmp_path / "wrong.yaml"
    path.write_text(raw.replace("expect_post: true", "expect_post: false"))
    report = await engine.run(load(path))
    assert report["exit_code"] == 1
    assert report["steps"][-1]["response"] == "timeout"
    assert report["steps"][-1]["posts"] == 1
    assert len(report["effects"]["posts"]) == 1
    assert report["cleanup"] == "passed"


@pytest.mark.anyio
async def test_replay_detects_different_effects():
    plan = load(EXAMPLES / "EMU-02.yaml")
    previous = await engine.run(plan)
    previous["effects"]["events"] = 99
    result = await engine.run(plan, previous)
    assert result["exit_code"] == 1 and not result["replay_match"]


@pytest.mark.anyio
async def test_replay_interrupted_starts_at_setup():
    plan = load(EXAMPLES / "EMU-02.yaml")
    result = await engine.run(plan, {"exit_code": 4, "snapshot": plan.snapshot})
    assert result["exit_code"] == 0 and result["steps"][0]["path"] == "1"
    assert result["effects"]["marker"] == 3


@pytest.mark.anyio
async def test_timeout_does_not_hide_delayed_commit(tmp_path):
    raw = (EXAMPLES / "EMU-03.yaml").read_text()
    path = tmp_path / "late.yaml"
    path.write_text(raw.replace("type: timeout", "type: delay", 1))
    report = await engine.run(load(path))
    assert report["exit_code"] == 1
    assert report["steps"][-1]["response"] == "timeout"
    assert report["steps"][-1]["posts"] == 1


@pytest.mark.anyio
async def test_parallel_publications_and_confirmed_rejection(tmp_path):
    path = tmp_path / "parallel.yaml"
    case = yaml.safe_load(HISTORY.read_text())
    case["steps"] = case["steps"][:1] + [
        {
            "action": "install_fault",
            "params": {
                "id": "pending",
                "phase": "before_effect",
                "enabled": True,
                "match": {"operation": "send_message"},
                "action": {"type": "attachment_not_ready"},
                "max_triggers": 1,
            },
        },
        {
            "action": "publish_photo",
            "params": {"ref": "photo", "expected_error": 400, "expect_post": False},
        },
        {
            "parallel": [
                {"action": "publish_photo", "params": {"ref": "photo", "post": name}}
                for name in ("left", "right")
            ],
            "timeout_ms": 2000,
        },
        {"action": "delete_post", "params": {"ref": "left"}},
        {"action": "read_history"},
        {"action": "observe", "params": {"observation": "faults.pending.triggered"}},
    ]
    case["assertions"][0]["value"] = 1
    path.write_text(yaml.safe_dump(case))
    report = await engine.run(load(path))
    assert report["exit_code"] == 0
    assert report["steps"][2]["response"] == 400
    assert report["steps"][-1]["value"] == 1
    assert report["effects"]["posts"] == ["4.2"]


def test_malformed_replay_does_not_start_server(tmp_path, monkeypatch):
    server = Mock(side_effect=AssertionError)
    monkeypatch.setattr(engine, "local_emulator", server)
    report = tmp_path / "broken.json"
    report.write_text(
        json.dumps(
            {
                "snapshot": load(HISTORY).snapshot,
                "steps": [None],
                "exit_code": 0,
                "effects": {},
                "assertions": [],
            }
        )
    )
    assert main(["replay", str(report), str(HISTORY), "--output", str(tmp_path)]) == 2
    server.assert_not_called()


def test_finish_if_cannot_skip_assertion_dependency(tmp_path):
    path = write(
        tmp_path,
        [
            {"finish_if": COUNTER},
            {"action": "send_text", "params": {"text": "go", "ref": "a"}},
        ],
        [{**COUNTER, "observation": "events.a.deliveries"}],
    )
    with pytest.raises(Invalid):
        load(path)


@pytest.mark.anyio
async def test_restore_after_interruption_skips_setup(monkeypatch):
    plan = load(EXAMPLES / "EMU-02.yaml")
    original = await engine.run(plan)
    assert original["exit_code"] == 0 and "state" not in plan.snapshot
    setup = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(Emulator, "setup", setup)
    previous = {"snapshot": original["snapshot"], "exit_code": 4}
    restored = await engine.run(plan, previous)
    setup.assert_not_called()
    assert restored["exit_code"] == 0 and restored["replay_match"] is None
    assert restored["effects"] == original["effects"]


@pytest.mark.anyio
async def test_restore_rejects_dirty_instance_without_reset():
    plan = load(HISTORY)
    async with engine.local_emulator(plan) as adapter:
        await adapter.setup()
        checkpoint = await adapter.checkpoint()
        with pytest.raises(Violation, match="чистый"):
            await adapter.restore(checkpoint)
        assert await adapter.checkpoint() == checkpoint


@pytest.mark.parametrize(
    "change", ["missing", "version", "permissions", "file", "extra"]
)
def test_invalid_checkpoint_rejected_before_start(tmp_path, monkeypatch, change):
    plan = load(HISTORY)
    state = initial_state(plan)
    snapshot = {**plan.snapshot, "state": state}
    if change == "missing":
        del snapshot["state"]
    elif change == "version":
        state["version"] = True
    elif change == "permissions":
        state["channel"]["permissions"] = []
    elif change == "file":
        state["files"][0]["name"] = "../outside"
    else:
        state["extra"] = "unexpected"
    path = tmp_path / "report.json"
    path.write_text(
        json.dumps({"snapshot": snapshot, "initialization": "setup", "exit_code": 4})
    )
    server = Mock(side_effect=AssertionError)
    monkeypatch.setattr(engine, "local_emulator", server)
    assert main(["replay", str(path), str(HISTORY), "--output", str(tmp_path)]) == 2
    server.assert_not_called()


@pytest.mark.anyio
async def test_readback_failure_prevents_steps(monkeypatch):
    plan = load(HISTORY)
    previous = {
        "snapshot": {**plan.snapshot, "state": initial_state(plan)},
        "exit_code": 4,
    }
    register = AsyncMock()
    monkeypatch.setattr(Emulator, "register", register)
    result = await engine.run(plan, previous)
    register.assert_awaited_once_with("seedling.png")
    assert result["steps"] == [] and result["exit_code"] == 1
    assert result["cleanup"] == "passed"
