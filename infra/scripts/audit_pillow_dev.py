"""Temporary S2 development policy. Remove before the first merge into main."""

import json
import os
import subprocess
import tomllib
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ADVISORY = "GHSA-rr9w-vmjp-9cg9"
EXPIRES = date(2027, 1, 15)


def development(event: str, ref: str, base: str) -> bool:
    if event == "pull_request":
        return base in {"develop", "s2-07-moderator-decisions"}
    return event == "push" and ref == "refs/heads/develop"


def eligible(root: Path, today: date) -> bool:
    if today >= EXPIRES:
        return False

    project = tomllib.loads((root / "pyproject.toml").read_text())
    if project.get("dependency-groups", {}).get("media") != ["pillow==13.0.0"]:
        return False
    lock = tomllib.loads((root / "uv.lock").read_text())
    versions = [p["version"] for p in lock["package"] if p["name"] == "pillow"]
    if versions != ["13.0.0"]:
        return False

    profile = root / "packages/contracts/policies/media-profile-v0.json"
    formats = json.loads(profile.read_text())["input"]["formats"]
    if set(formats) != {"jpeg", "png", "webp"}:
        return False
    apps = root / "apps"
    return (apps / "media-worker/decode.py").is_file() and not any(
        "ImageMath" in path.read_text() for path in apps.rglob("*.py")
    )


def main() -> int:
    event = os.getenv("GITHUB_EVENT_NAME", "")
    ref = os.getenv("GITHUB_REF", "")
    base = os.getenv("GITHUB_BASE_REF", "")
    command = ["uv", "audit", "--locked"]
    if development(event, ref, base) and eligible(ROOT, datetime.now(UTC).date()):
        print(
            f"::warning::Development only: Pillow 13.0.0 {ADVISORY} "
            f"until a fix is available or {EXPIRES} UTC. Remove before main.",
            flush=True,
        )
        command.extend(["--ignore-until-fixed", ADVISORY])

    result = subprocess.run(command, cwd=ROOT, check=False)  # noqa: S603 - fixed uv arguments
    if base == "main" or ref == "refs/heads/main":
        print(
            "::error::Remove the temporary Pillow policy and restore uv audit --locked before main."
        )
        return 1
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
