"""Release boundary and revocation tests for the temporary S2 exception."""

import json
import subprocess
import sys
from datetime import date
from unittest.mock import Mock

import audit_pillow_dev as audit
import pytest


@pytest.mark.parametrize(
    ("event", "ref", "base", "exception", "blocked"),
    [
        ("pull_request", "refs/pull/52/merge", "develop", True, False),
        (
            "pull_request",
            "refs/pull/46/merge",
            "s2-07-moderator-decisions",
            True,
            False,
        ),
        ("push", "refs/heads/develop", "", True, False),
        ("pull_request", "refs/pull/99/merge", "main", False, True),
        ("push", "refs/heads/main", "", False, True),
        ("workflow_dispatch", "refs/heads/develop", "", False, False),
        ("schedule", "refs/heads/develop", "", False, False),
        ("pull_request", "refs/pull/99/merge", "release", False, False),
        ("", "", "", False, False),
    ],
)
def test_audit_boundary(monkeypatch, event, ref, base, exception, blocked):
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("GITHUB_BASE_REF", base)
    monkeypatch.setattr(audit, "eligible", lambda *_: True)
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(audit.subprocess, "run", run)
    assert audit.main() == int(blocked)
    args = ["uv", "audit", "--locked"]
    if exception:
        args += ["--ignore-until-fixed", "GHSA-rr9w-vmjp-9cg9"]
    run.assert_called_once_with(args, cwd=audit.ROOT, check=False)
    run.return_value.returncode = 2
    assert audit.main() != 0


def test_exception_expires_and_is_bound_to_worker_and_lock(tmp_path):
    project = tmp_path / "pyproject.toml"
    project.write_text('[dependency-groups]\nmedia = ["pillow==13.0.0"]')
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname="pillow"\nversion="13.0.0"')
    profile = tmp_path / "packages/contracts/policies/media-profile-v0.json"
    profile.parent.mkdir(parents=True)
    profile.write_text('{"input":{"formats":["jpeg","png","webp"]}}')
    decoder = tmp_path / "apps/media-worker/decode.py"
    decoder.parent.mkdir(parents=True)
    decoder.touch()
    today = date(2027, 1, 14)
    assert audit.eligible(tmp_path, today)
    assert not audit.eligible(tmp_path, date(2027, 1, 15))
    decoder.write_text("from PIL import ImageMath")
    assert not audit.eligible(tmp_path, today)
    decoder.write_text("")
    profile.write_text('{"input":{"formats":["jpeg","png","webp","tiff"]}}')
    assert not audit.eligible(tmp_path, today)
    profile.write_text('{"input":{"formats":["jpeg","png","webp"]}}')
    lock.write_text('[[package]]\nname="pillow"\nversion="13.0.1"')
    assert not audit.eligible(tmp_path, today)


def test_tiff_is_refused_before_conversion(tmp_path):
    decoder = audit.ROOT / "apps/media-worker/decode.py"
    if not decoder.exists():
        pytest.skip("Media worker arrives with S2-04")
    image = pytest.importorskip("PIL.Image")
    source = tmp_path / "input.png"
    output = tmp_path / "output.jpg"
    image.new("RGB", (512, 512)).save(source, format="TIFF")
    profile = audit.ROOT / "packages/contracts/policies/media-profile-v0.json"
    result = subprocess.run(  # noqa: S603 - project decoder and synthetic input
        [sys.executable, str(decoder), str(profile), str(source), str(output)],
        capture_output=True,
        check=True,
        timeout=5,
    )
    assert json.loads(result.stdout) == {
        "reason": "UNSUPPORTED_FORMAT",
        "detected_format": "tiff",
    }
    assert not output.exists()
