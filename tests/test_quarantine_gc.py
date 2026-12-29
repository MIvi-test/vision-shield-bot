"""GC boundaries, race windows and limits without waiting for wall-clock time."""

import sys
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
import run_quarantine_gc as cli
from backend.media_intake import quarantine_key
from backend.quarantine_gc import candidate, collect
from botocore.exceptions import ClientError

NOW = datetime(2026, 12, 22, 16, tzinfo=UTC)
CUTOFF = NOW - timedelta(hours=48)


def original():
    return {
        "Key": quarantine_key(uuid4(), uuid4()),
        "LastModified": CUTOFF,
        "ETag": f'"{uuid4().hex}"',
    }


def test_only_canonical_old_originals():
    item = original()
    assert candidate(item, CUTOFF)
    assert not candidate(item | {"LastModified": CUTOFF + timedelta(seconds=1)}, CUTOFF)
    assert not candidate(item | {"ETag": ""}, CUTOFF)
    for key in (
        "submissions/bad/uuid/original",
        item["Key"].replace("original", "preview"),
        item["Key"].replace("-", ""),
        item["Key"] + "/original",
        item["Key"].replace("submissions", "other"),
    ):
        assert not candidate(item | {"Key": key}, CUTOFF)


def stack(objects):
    db = Mock()
    db.transaction.return_value = nullcontext()

    def execute(query, params=None):
        if "pg_try_advisory_xact_lock" in query:
            assert params is not None
            return [(lock,) for lock in params[0]]
        if "gc_protected_keys" in query:
            assert params is not None
            return [(key,) for key in params[2]]
        return Mock(fetchone=lambda: (True,))

    db.execute.side_effect = execute
    storage = Mock()
    by_key = {obj["Key"]: obj for obj in objects}
    storage.get_paginator.return_value.paginate.return_value = [
        {"Contents": objects[i : i + 500]} for i in range(0, len(objects), 500)
    ]
    storage.list_objects_v2.side_effect = lambda **kw: {
        "Contents": [by_key[kw["Prefix"]]]
    }
    return db, storage


@pytest.mark.parametrize("apply", [True, False])
def test_page_boundary_and_cap_including_precondition_failure(apply):
    objects = [original() for _ in range(502)]
    objects[0]["LastModified"] = NOW
    db, storage = stack(objects)
    conflict = ClientError(
        {"ResponseMetadata": {"HTTPStatusCode": 412}}, "DeleteObject"
    )
    storage.delete_object.side_effect = [conflict] + [None] * 499
    report = collect(db, storage, now=NOW, apply=apply)
    storage.get_paginator.return_value.paginate.assert_called_once_with(
        Bucket="quarantine", Prefix="submissions/", PaginationConfig={"PageSize": 500}
    )
    assert report.capped and report.candidates == 500 and report.scanned == 502
    assert report.attempted == storage.delete_object.call_count == (500 if apply else 0)
    assert report.deleted == (499 if apply else 0)
    if apply:
        assert storage.delete_object.call_args.kwargs == {
            "Bucket": "quarantine",
            "Key": objects[500]["Key"],
            "IfMatch": objects[500]["ETag"],
        }


def test_reference_appears_while_acquiring_lock():
    db, storage = stack([original()])
    execute = db.execute.side_effect
    marked = False

    def race(query, params=None):
        nonlocal marked
        if "gc_protected_keys" in query:
            assert params is not None
            if marked:
                return []
            marked = True
        return execute(query, params)

    db.execute.side_effect = race
    assert collect(db, storage, now=NOW, apply=True).candidates == 0
    storage.delete_object.assert_not_called()


def test_replacement_with_identical_bytes_is_too_young():
    obj = original()
    db, storage = stack([obj])
    storage.list_objects_v2.side_effect = None
    storage.list_objects_v2.return_value = {"Contents": [obj | {"LastModified": NOW}]}
    assert collect(db, storage, now=NOW, apply=True).changed == 1
    storage.delete_object.assert_not_called()


def test_lost_db_connection_stops_sweep():
    db, storage = stack([original(), original()])
    storage.delete_object.side_effect = lambda **kw: setattr(
        db.execute, "side_effect", ConnectionError
    )
    with pytest.raises(ConnectionError):
        collect(db, storage, now=NOW, apply=True)
    assert storage.delete_object.call_count == 1


def test_schedule_skips_current_slot_even_on_restart():
    midnight = NOW.replace(hour=0)
    assert cli.next_run(midnight, 12) == midnight.replace(hour=12)
    assert cli.next_run(midnight, 24) == midnight + timedelta(days=1)
    assert (
        cli.next_run(NOW, 12) == cli.next_run(NOW, 24) == midnight + timedelta(days=1)
    )


@pytest.mark.parametrize("args", [["--interval-hours", "6"], ["--mode", "apply"]])
def test_no_fast_schedule_or_unscheduled_apply(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["gc", *args])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_preview_is_default(monkeypatch):
    run = Mock()
    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr(sys, "argv", ["gc"])
    cli.main()
    run.assert_called_once_with(apply=False)
