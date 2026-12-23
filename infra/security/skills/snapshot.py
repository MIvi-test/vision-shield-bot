"""Extract audited data from a Git commit without checking out candidate code."""

import argparse
import re
import subprocess
from pathlib import Path

SKILL_ROOT = ".agents/skills"
LOCK = "infra/security/skills/skills.lock.json"
INSTRUCTION_NAMES = {"AGENTS.md", "AGENTS.override.md"}
AUDIT_FILES = {
    ".github/CODEOWNERS",
    ".github/workflows/skills-security-pr.yml",
    ".github/workflows/skills-security.yml",
    "tests/test_skills_audit.py",
}
MAX_BLOBS = 1025
MAX_BLOB_SIZE = 128 * 1024
MAX_TOTAL_SIZE = 8 * 1024 * 1024


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], timeout=30)  # noqa: S603, S607 - git on runner PATH


def commit_sha(revision: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise argparse.ArgumentTypeError("Expected a full commit SHA")
    return revision


def audit_changed(base: str, candidate: str) -> bool:
    paths = git(
        "diff", "--no-renames", "--name-only", "-z", f"{base}...{candidate}", "--"
    )
    return any(
        path in AUDIT_FILES
        or path == "infra/security/skills"
        or path.startswith("infra/security/skills/")
        or ".agents" in path.split("/")
        or not INSTRUCTION_NAMES.isdisjoint(path.split("/"))
        for path in paths.decode("utf-8", errors="surrogateescape").split("\0")
    )


def snapshot(revision: str, destination: Path) -> None:
    records = git("ls-tree", "-r", "-t", "-l", "-z", revision).split(b"\0")
    selected = []
    total_bytes = 0
    for record in filter(None, records):
        metadata, raw_path = record.split(b"\t", 1)
        mode, _, oid, size = metadata.split()
        path = raw_path.decode("utf-8", errors="surrogateescape")
        in_skill_root = path.startswith(f"{SKILL_ROOT}/")
        scoped_path = path.removeprefix(f"{SKILL_ROOT}/")
        if path != SKILL_ROOT and "/.agents/skills/" in f"/{scoped_path}/":
            raise ValueError("Nested skill roots require an audit policy change")
        if (
            path.rsplit("/", 1)[-1] == ".agents" or path == SKILL_ROOT
        ) and mode != b"040000":
            raise ValueError("Skill root is not a Git tree")
        is_instruction = path.rsplit("/", 1)[-1] in INSTRUCTION_NAMES
        if path != LOCK and not in_skill_root and not is_instruction:
            continue
        if mode == b"040000" and path != LOCK and not is_instruction:
            continue
        if mode != b"100644":
            raise ValueError("Only regular, non-executable audit blobs are accepted")
        size_bytes = int(size)
        total_bytes += size_bytes
        if (
            size_bytes > MAX_BLOB_SIZE
            or total_bytes > MAX_TOTAL_SIZE
            or len(selected) >= MAX_BLOBS
        ):
            raise ValueError("Candidate snapshot exceeds its size budget")
        if not all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
            for part in path.split("/")
        ):
            raise ValueError("Unsupported Git path in audit snapshot")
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
    parser.add_argument("revision", type=commit_sha)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--compare", type=commit_sha)
    parser.add_argument("--scope-only", action="store_true")
    args = parser.parse_args()
    if args.compare:
        decision = "scan" if audit_changed(args.compare, args.revision) else "skip"
        if args.scope_only or decision == "skip":
            print(decision)
            return
    elif args.scope_only:
        parser.error("--scope-only requires --compare")
    snapshot(args.revision, args.destination)
    print("scan")


if __name__ == "__main__":
    main()
