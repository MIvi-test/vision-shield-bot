"""Full-stack invariants for the disposable S2 Compose project."""

import asyncio
import time
from io import BytesIO
from uuid import UUID

from smoke_compose import require


def replay_max(smoke, event_id):
    before = smoke.state()
    replay = smoke.control(f"/events/{event_id}/replay", {})
    require(replay["event_id"] == event_id, "Replay changed MAX event ID")
    marker = replay["marker"]
    require(marker > before["marker"], "Replay did not advance delivery marker")
    smoke.until(
        lambda: smoke.sql("SELECT marker FROM max_polling_cursors") == marker,
        "polling cursor after replay",
    )
    after = smoke.state()
    require(
        len(before["submissions"]) == 1
        and after["submissions"] == before["submissions"]
        and after["inbox"] == before["inbox"],
        "Replay changed inbox or submission",
    )
    return {"submissions": 1, "cursor_advanced": True}


def test_image(color):
    from PIL import Image

    data = BytesIO()
    Image.new("RGB", (512, 512), color).save(data, "PNG")
    return data.getvalue()


def unknown(smoke, submission):
    ids = smoke.sql(
        "SELECT coalesce(json_agg(submission_id),'[]') FROM publication_operations "
        "WHERE state='publication_unknown'"
    )
    return submission in ids


def check_timeout(smoke, phase, csrf):
    before = len(smoke.control("/channels/-2001/messages")["messages"])
    expected = int(phase == "after_effect")
    file = smoke.control(
        "/files?name=timeout.png", test_image("blue" if expected else "green")
    )
    smoke.send(file_id=file["file_id"])
    pending = smoke.until(
        lambda: smoke.sql(
            "SELECT coalesce(json_agg(id),'[]') FROM submissions WHERE status='review_required'"
        ),
        "review for publisher timeout",
    )
    require(len(pending) == 1, "Ambiguous submission for Publisher timeout")
    submission = str(UUID(pending[0]))
    path = f"/submissions/{submission}"
    detail = smoke.panel_request(path)
    rule = {
        "id": "publisher-" + phase,
        "enabled": True,
        "phase": phase,
        "match": {"operation": "send_message", "chat_id": -2001},
        "max_triggers": 1,
        "action": {"type": "timeout", "delay_ms": 35000},
    }
    # Count incoming requests even if a retry fails before reaching after_effect.
    probe = {
        **rule,
        "id": "requests-" + phase,
        "phase": "before_effect",
        "probability": 0.0,
    }
    smoke.control(
        "/fault-profile",
        {"version": 1, "seed": 0, "rules": [probe, rule]},
        method="PUT",
    )
    try:
        smoke.panel_request(
            path + "/decision",
            {"decision": "approve", "version": detail["version"]},
            csrf=csrf,
        )
        smoke.until(lambda: unknown(smoke, submission), "publication_unknown")
        smoke.run("restart", "publisher")
        # Observe beyond the server delay, including another publisher poll.
        end = time.monotonic() + 7
        while True:
            stats = smoke.control("/faults/publisher-" + phase)
            requests = smoke.control("/faults/requests-" + phase)["matched"]
            require(
                requests == stats["matched"] == stats["triggered"] == 1,
                "Unexpected Publisher retry",
            )
            posts = len(smoke.control("/channels/-2001/messages")["messages"]) - before
            require(posts == expected, "Wrong post count after timeout")
            if time.monotonic() >= end:
                break
            time.sleep(0.5)
        require(
            smoke.run("ps", "--status", "running", "--services", "publisher")
            == "publisher",
            "Publisher failed to restart",
        )
        require(unknown(smoke, submission), "Unknown outcome was overwritten")
        return {
            "phase": phase,
            "posts": posts,
            "requests": requests,
            "observation_s": 7,
            "publisher_restarted": True,
        }
    finally:
        smoke.control(
            "/fault-profile", {"version": 1, "seed": 0, "rules": []}, method="PUT"
        )


class Stack:
    """Only trusted, predefined operations may run Docker or query PostgreSQL."""

    def __init__(self, smoke, *, broker_faults=False):
        self.smoke = smoke
        self.actions = {
            "CI-01": smoke.approve,
            "CI-05": lambda: replay_max(smoke, smoke.original_event),
            "CI-08": smoke.check_restart_before_ack,
            "CI-09": smoke.replay_result,
            "CI-04": smoke.duplicate,
            "CI-03": smoke.corrupt,
            "CI-02": smoke.browser_rejection,
            "CI-06": lambda: check_timeout(smoke, "before_effect", smoke.csrf),
            "CI-07": lambda: check_timeout(smoke, "after_effect", smoke.csrf),
        }

        if broker_faults:
            from s2_broker_faults import check_backpressure, exhaust_retries

            self.actions["STACK-03"] = lambda: exhaust_retries(
                smoke, test_image("yellow")
            )
            self.actions["STACK-04/05"] = lambda: check_backpressure(
                smoke, test_image("red")
            )

    async def action(self, step, label, record):
        name = step["action"]
        print(f"Running {name}", flush=True)
        record["evidence"] = await asyncio.to_thread(self.actions[name]) or {}

    async def observe(self, key):
        queries = {
            "unknown": "SELECT count(*) FROM publication_operations WHERE state='publication_unknown'",
            "sent": "SELECT count(*) FROM publication_operations WHERE state='sent'",
            "consents": "SELECT count(*) FROM consents",
        }
        return await asyncio.to_thread(self.smoke.sql, queries[key])

    async def check_history(self, record):
        history = await asyncio.to_thread(
            self.smoke.control, "/channels/-2001/messages"
        )
        record["posts"] = len(history["messages"])
        require(
            record["posts"]
            == (2 if record["action"] in {"CI-07", "STACK-03", "STACK-04/05"} else 1),
            "Unexpected channel history",
        )

    async def execute(self, report):
        from infra.scenario_runner.engine import execute

        scenario = {
            "steps": [{"action": name} for name in self.actions],
            "assertions": [
                {"observation": name, "op": "eq", "value": count}
                for name, count in (("consents", 1), ("sent", 1), ("unknown", 2))
            ],
        }
        await execute(self, scenario, report)
