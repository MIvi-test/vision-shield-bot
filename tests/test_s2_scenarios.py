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
    ("phase", "posts", "requests", "publisher", "success"),
    [
        ("before_effect", 0, 1, "publisher", True),
        ("after_effect", 1, 1, "publisher", True),
        ("after_effect", 0, 1, "publisher", False),
        ("before_effect", 1, 1, "publisher", False),
        ("after_effect", 1, 2, "publisher", False),
        ("after_effect", 1, 1, "", False),
    ],
)
def test_timeout(monkeypatch, phase, posts, requests, publisher, success):
    smoke = Mock()
    monkeypatch.setattr(s2_scenarios, "time", Mock(monotonic=Mock(side_effect=[0, 8])))
    monkeypatch.setattr(s2_scenarios, "test_image", lambda color: b"synthetic")
    submission = str(uuid4())
    smoke.sql.side_effect = [[submission], [submission], [submission]]
    smoke.run.return_value = publisher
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
        smoke.run.assert_any_call("restart", "publisher")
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


def test_duplicate_uses_distinct_file_and_preserves_pending_review():
    from smoke_s2_backend import S2BackendSmoke

    smoke = Mock(review_bytes=b"synthetic", review_file="first", review_id="review")
    smoke.panel_request.return_value = {"status": "review_required", "version": 4}
    smoke.control.return_value = {"file_id": "second"}
    smoke.sql.side_effect = [1, 2]
    smoke.until.side_effect = lambda probe, description: probe()
    S2BackendSmoke.duplicate(smoke)
    smoke.control.assert_called_once_with("/files?name=copy.jpg", b"synthetic")
    smoke.send.assert_called_once_with(file_id="second")
    smoke.control.return_value = {"file_id": "first"}
    with pytest.raises(SmokeError, match="reused"):
        S2BackendSmoke.duplicate(smoke)


@pytest.mark.parametrize("reason", ["version_conflict", "invalid_state"])
def test_corrupt_checks_current_version_and_conflict_reason(reason):
    from smoke_s2_backend import S2BackendSmoke

    smoke = Mock()
    submission = str(uuid4())
    smoke.control.side_effect = [{"file_id": "broken"}, {"messages": [{}]}]
    smoke.sql.side_effect = [2, submission, 1, 3]
    smoke.until.side_effect = lambda probe, description: probe()
    smoke.panel_request.side_effect = [
        {"status": "rejected", "version": 5},
        {},
        {"code": reason},
    ]
    if reason == "invalid_state":
        S2BackendSmoke.corrupt(smoke)
    else:
        with pytest.raises(SmokeError, match="bypassed"):
            S2BackendSmoke.corrupt(smoke)
    smoke.panel_request.assert_called_with(
        f"/submissions/{submission}/decision",
        {"decision": "approve", "version": 5},
        csrf=smoke.csrf,
        expected=409,
    )


def test_extended_broker_faults_are_opt_in():
    assert "STACK-03" not in Stack(Mock()).actions
    assert list(Stack(Mock(), broker_faults=True).actions)[-2:] == [
        "STACK-03",
        "STACK-04/05",
    ]


def test_real_retry_chain_requires_same_task_and_both_delays():
    from s2_broker_faults import check_delays

    events = [
        {
            "queue": f"media.tasks.{i}",
            "event_id": "task",
            "time": t,
            "error_code": "STORAGE_UNAVAILABLE",
        }
        for i, t in enumerate([0, 10, 60], start=1)
    ]
    events.append(
        {
            "queue": "media.exhausted",
            "event_id": "task",
            "time": 61,
            "error_code": "RETRIES_EXHAUSTED",
        }
    )
    assert check_delays(events) == [10, 50]
    events[2]["time"] = 59
    with pytest.raises(SmokeError, match="delay"):
        check_delays(events)
    events[1]["event_id"] = "unrelated"
    with pytest.raises(SmokeError, match="Task changed"):
        check_delays(events)


def test_failed_confirm_during_fill_cannot_be_mistaken_for_overflow():
    from pika.exceptions import NackError
    from s2_broker_faults import fill_results

    smoke = Mock()
    smoke.publish_saved_result.side_effect = NackError([])
    with pytest.raises(SmokeError, match="early"):
        fill_results(smoke)
    smoke.media_connection.return_value.close.assert_called_once()


def test_saturation_waits_for_confirmed_depth_before_starting_worker(monkeypatch):
    import s2_broker_faults as broker

    smoke = Mock()
    monkeypatch.setattr(broker, "queue_photo", Mock())
    monkeypatch.setattr(broker, "fill_results", lambda smoke: 513)
    smoke.queue_counts.side_effect = [
        {"backend.results.1": (0, 0)},  # Before filling.
        {"backend.results.1": (0, 0)},  # Stale sample after publisher NACK.
        {"backend.results.1": (512, 0)},
        {"backend.results.1": (513, 0)},
    ]

    def wait(probe, description, timeout):
        assert timeout == 30
        assert not probe()
        assert not probe()
        assert probe()

    smoke.until.side_effect = wait
    smoke.run.side_effect = ["", "100", "Worker exited for an unrelated reason"]
    with pytest.raises(SmokeError, match="publisher NACK"):
        broker.check_backpressure(smoke, b"photo")
    assert smoke.queue_counts.call_count == 4
