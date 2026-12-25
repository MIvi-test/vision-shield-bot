"""Integration runner invariants without a container runtime."""

import asyncio
from unittest.mock import Mock
from uuid import uuid4

import pytest
import s2_scenarios
from s2_scenarios import Stack, check_timeout, replay_max
from smoke_compose import SmokeError


def test_replay_waits_for_cursor():
    smoke = Mock()
    smoke.state.return_value = {
        "marker": 2,
        "submissions": [{"version": 4}],
        "inbox": 3,
    }
    smoke.control.return_value = {"event_id": 1, "marker": 3}
    smoke.sql.side_effect = [2, 3]

    def wait(probe, description):
        assert not probe()
        assert probe()

    smoke.until.side_effect = wait
    assert replay_max(smoke, 1)["cursor_advanced"]
    smoke.control.assert_called_once_with("/events/1/replay", {})


@pytest.mark.parametrize(
    ("phase", "posts", "requests", "success"),
    [
        ("before_effect", 0, 1, True),
        ("after_effect", 1, 1, True),
        ("after_effect", 0, 1, False),
        ("before_effect", 1, 1, False),
        ("after_effect", 1, 2, False),
    ],
)
def test_timeout(monkeypatch, phase, posts, requests, success):
    smoke = Mock()
    monkeypatch.setattr(s2_scenarios, "time", Mock(monotonic=Mock(side_effect=[0, 8])))
    monkeypatch.setattr(s2_scenarios, "test_image", lambda color: b"synthetic")
    submission = str(uuid4())
    smoke.sql.side_effect = [[submission], [submission], [submission]]
    smoke.until.side_effect = lambda probe, description: probe()
    smoke.panel_request.return_value = {"version": 2}
    smoke.control.side_effect = [
        {"messages": [{}]},
        {"file_id": 1},
        {},
        {"matched": 1, "triggered": 1},
        {"matched": requests},
        {"messages": [{}] * (posts + 1)},
        {},
    ]
    if success:
        assert check_timeout(smoke, phase, None)["posts"] == posts
    else:
        with pytest.raises(SmokeError):
            check_timeout(smoke, phase, None)
    assert smoke.control.call_args.args[1]["rules"] == []


def test_runner_stops_on_failed_invariant():
    smoke = Mock()
    smoke.approve.return_value = None
    smoke.control.return_value = {"messages": []}
    report = {"steps": [], "assertions": []}
    with pytest.raises(SmokeError):
        asyncio.run(Stack(smoke).execute(report))
    assert report["steps"][0]["action"] == "CI-01"
    assert report["steps"][0]["status"] == "failed"
    smoke.check_restart_before_ack.assert_not_called()
