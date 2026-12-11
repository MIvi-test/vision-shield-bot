"""Extract skill data from a Git commit without checking out candidate code."""

import argparse
import re
import subprocess
from pathlib import Path

SKILL_ROOT = ".agents/skills"
LOCK = "infra/security/skills/skills.lock.json"
MAX_BLOBS = 1025
MAX_BLOB_SIZE = 128 * 1024
MAX_TOTAL_SIZE = 8 * 1024 * 1024


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], timeout=30)


def snapshot(revision: str, destination: Path) -> None:
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("Expected a commit SHA")
    records = git("ls-tree", "-r", "-t", "-l", "-z", revision).split(b"\0")
    selected = []
    total_bytes = 0
    for record in filter(None, records):
        metadata, raw_path = record.split(b"\t", 1)
        mode, _, oid, size = metadata.split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        if "/.agents/skills/" in f"/{path}/" and not path.startswith(SKILL_ROOT):
            raise ValueError("Nested skill roots require an audit policy change")
        if path in {".agents", SKILL_ROOT} and mode != b"040000":
            raise ValueError("Skill root is not a Git tree")
        if path != LOCK and not path.startswith(f"{SKILL_ROOT}/"):
            continue
        if mode == b"040000" and path != LOCK:
            continue
        if mode != b"100644":
            raise ValueError("Only regular, non-executable skill blobs are accepted")
        size_bytes = int(size)
        total_bytes += size_bytes
        if (
            size_bytes > MAX_BLOB_SIZE
            or total_bytes > MAX_TOTAL_SIZE
            or len(selected) >= MAX_BLOBS
        ):
            raise ValueError("Candidate skill snapshot exceeds its size budget")
        if not all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
            for part in path.split("/")
        ):
            raise ValueError("Unsupported Git path in skill snapshot")
        selected.append((path, oid.decode("ascii")))
    if not any(path == LOCK for path, _ in selected):
        raise ValueError("Candidate commit lacks a skill lock")
    destination.mkdir()
    for path, oid in selected:
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("cat-file", "blob", oid))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    snapshot(args.revision, args.destination)


if __name__ == "__main__":
    main()
