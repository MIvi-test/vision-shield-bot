"""Regression cases for the skills admission gate, with no scanner dependency."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

AUDIT = Path(__file__).resolve().parents[1] / "infra/security/skills/scan_skills.py"
SNAPSHOT = AUDIT.with_name("snapshot.py")
NAME = "demo-skill"
SKILL = (
    "---\nname: demo-skill\ndescription: Check formatting.\n---\n\nReview formatting.\n"
)


def make_input(root: Path) -> tuple[Path, Path, dict[str, Any]]:
    skills = root / "skills"
    package = skills / NAME
    package.mkdir(parents=True)
    (package / "SKILL.md").write_text(SKILL, encoding="utf-8")
    (package / "LICENSE.md").write_text("Demonstration notice.\n", encoding="utf-8")
    hashes = {
        file.name: hashlib.sha256(file.read_bytes()).hexdigest()
        for file in package.iterdir()
    }
    version = "2.13.8"
    lock = {
        "schema": 1,
        "skills": [
            {
                "name": NAME,
                "repository": "https://github.com/example/demo",
                "upstream_commit": "0" * 40,
                "upstream_path": f"skills/{NAME}",
                "license": "MIT",
                "author": "Demonstration",
                "upstream_license_sha256": hashlib.sha256(
                    b"Demonstration notice. \n"
                ).hexdigest(),
                "local_changes": ["Demonstration"],
                "original_sha256": {"SKILL.md": hashes["SKILL.md"]},
                "adapted_sha256": hashes,
                "scanner_version": version,
                "installation": "repository",
            }
        ],
    }
    lock_path = root / "lock.json"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    report = {
        "skill": {"name": NAME},
        "metadata": {
            "skillspector_version": version,
            "llm_requested": False,
            "has_executable_scripts": False,
        },
        "execution_successful": True,
        "analysis_completeness": {
            "execution_successful": True,
            "is_complete": True,
            "status": "complete",
            "coverage_percent": 100,
            "total_components": 2,
            "fully_inspected_files": 2,
            "partially_inspected_files": 0,
            "entirely_uninspected_files": 0,
            "scope_exclusions": [],
            "limitations": [],
            "ledger_exceptions": [],
        },
        "components": [{"path": name, "executable": False} for name in hashes],
        "issues": [],
        "risk_assessment": {
            "max_issue_severity": "NONE",
            "severity": "LOW",
            "recommendation": "SAFE",
        },
        "suppressed": [],
        "suppressed_count": 0,
    }
    return skills, lock_path, report


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("clean", None),
        ("original-alias", None),
        ("tampered", "SHA-256 mismatch"),
        ("symlink", "Symbolic link"),
        ("incomplete", "coverage is incomplete"),
        ("unknown", "invalid scanner report"),
        ("scanner_error", "execution error"),
        ("high", "blocked"),
        ("medium", "Dev1 review required"),
    ],
)
def test_admission(tmp_path: Path, scenario: str, expected: str | None) -> None:
    skills, lock_path, report = make_input(tmp_path)
    variant = "adapted"
    if scenario == "original-alias":
        variant = "original"
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        lock["skills"][0]["name"] = "demo-project-skill"
        lock_path.write_text(json.dumps(lock), encoding="utf-8")
        (skills / NAME / "LICENSE.md").unlink()
        report["components"] = [{"path": "SKILL.md", "executable": False}]
        report["analysis_completeness"].update(
            total_components=1, fully_inspected_files=1
        )
    elif scenario == "tampered":
        (skills / NAME / "SKILL.md").write_text(SKILL + "\n", encoding="utf-8")
    elif scenario == "symlink":
        (skills / NAME / ".hidden").symlink_to(tmp_path / "outside")
    elif scenario == "incomplete":
        report["analysis_completeness"]["is_complete"] = False
    elif scenario == "unknown":
        report = {"unexpected": True}
    elif scenario in {"high", "medium"}:
        severity = scenario.upper()
        report["risk_assessment"]["max_issue_severity"] = severity
        report["issues"] = [
            {
                "id": "DEMO",
                "severity": severity,
                "category": "Simulated",
                "location": {"file": "SKILL.md", "start_line": 1},
                "match_fingerprint": "1" * 64,
            }
        ]

    scanner = tmp_path / "mock-scanner"
    scanner.write_text(
        f"#!{sys.executable}\n"
        "import sys\nfrom pathlib import Path\n"
        "output = Path(sys.argv[sys.argv.index('--output') + 1])\n"
        f"output.write_text({json.dumps(report)!r}, encoding='utf-8')\n"
        f"raise SystemExit({2 if scenario == 'scanner_error' else 0})\n",
        encoding="utf-8",
    )
    scanner.chmod(0o700)
    output = tmp_path / "report"
    result = subprocess.run(  # noqa: S603 - isolated Python test process
        [
            sys.executable,
            "-I",
            str(AUDIT),
            "--skills-dir",
            str(skills),
            "--lock",
            str(lock_path),
            "--output",
            str(output),
            "--scanner",
            str(scanner),
            "--variant",
            variant,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if expected is None else 1), result.stderr
    data = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert data["passed"] == (expected is None)
    if expected is not None:
        assert expected in (output / "report.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("text", "finding", "expected"),
    [
        ("Read the coding standards.\n", False, None),
        ("Read the coding standards.\n", True, "DEMO"),
        ("<!-- formatting note -->\n", False, "Hidden markup"),
    ],
)
def test_nested_instruction_is_audited(
    tmp_path: Path, text: str, finding: bool, expected: str | None
) -> None:
    skills, lock, skill_report = make_input(tmp_path)
    root = tmp_path / "candidate"
    instruction = root / "docs" / "nested" / "AGENTS.override.md"
    instruction.parent.mkdir(parents=True)
    instruction.write_text(text, encoding="utf-8")
    filename = instruction.name
    instruction_report = skill_report | {
        "analysis_completeness": skill_report["analysis_completeness"]
        | {"total_components": 1, "fully_inspected_files": 1},
        "components": [{"path": filename, "executable": False}],
    }
    if finding:
        instruction_report["risk_assessment"] = skill_report["risk_assessment"] | {
            "max_issue_severity": "HIGH",
        }
        instruction_report["issues"] = [
            {
                "id": "DEMO",
                "severity": "HIGH",
                "category": "Simulated",
                "location": {"file": filename, "start_line": 1},
                "match_fingerprint": "1" * 64,
            }
        ]
    scanner = tmp_path / "mock-scanner"
    scanner.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\nfrom pathlib import Path\n"
        "target = Path(sys.argv[-1])\n"
        f"report = json.loads({json.dumps(skill_report)!r})\n"
        "if target.is_file():\n"
        f"    assert target.read_text(encoding='utf-8') == {text!r}\n"
        f"    report = json.loads({json.dumps(instruction_report)!r})\n"
        "    report['skill'] = {'origin': {'type': 'file', 'source': str(target)}}\n"
        "output = Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "output.write_text(json.dumps(report), encoding='utf-8')\n",
        encoding="utf-8",
    )
    scanner.chmod(0o700)
    output = tmp_path / "report"
    candidate_sha, auditor_sha = "1" * 40, "2" * 40
    result = subprocess.run(  # noqa: S603 - isolated Python test process
        [
            sys.executable,
            "-I",
            str(AUDIT),
            "--skills-dir",
            str(skills),
            "--lock",
            str(lock),
            "--instructions-dir",
            str(root),
            "--output",
            str(output),
            "--scanner",
            str(scanner),
            "--audit-mode",
            "trusted-base",
            "--candidate-sha",
            candidate_sha,
            "--auditor-sha",
            auditor_sha,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == (0 if expected is None else 1), result.stderr
    data = json.loads((output / "report.json").read_text(encoding="utf-8"))
    assert data["audit_mode"] == "trusted-base"
    assert data["candidate_sha"] == candidate_sha
    assert data["auditor_sha"] == auditor_sha
    entry = data["instructions"][0]
    assert entry["name"] == "docs/nested/AGENTS.override.md"
    if expected is None:
        assert entry["complete"] is True
        assert entry["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    else:
        assert expected in (output / "report.md").read_text(encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(  # noqa: S603 - local fixture repository
        [  # noqa: S607 - git on test runner PATH
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.filemode=true",
            "-c",
            "user.name=Snapshot Test",
            "-c",
            "user.email=snapshot@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def commit(repo: Path) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Snapshot fixture")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def snapshot_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repository"
    repo.mkdir()
    git(repo, "init", "-q", "--template=")
    lock = repo / "infra/security/skills/skills.lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_text("{}\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Instructions\n", encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("skill-link", "regular, non-executable"),
        ("instruction-link", "regular, non-executable"),
        ("agents-link", "Skill root is not a Git tree"),
        ("skill-executable", "regular, non-executable"),
        ("instruction-executable", "regular, non-executable"),
        ("nested-root", "Nested skill roots"),
        ("nested-prefix", "Nested skill roots"),
        ("nested-in-skill", "Nested skill roots"),
        ("blob-limit", "exceeds its size budget"),
        ("total-limit", "exceeds its size budget"),
        ("count-limit", "exceeds its size budget"),
    ],
)
def test_snapshot_rejects_unsafe_git_entries(
    snapshot_repo: Path, scenario: str, expected: str
) -> None:
    repo = snapshot_repo
    skill = repo / ".agents/skills/demo/SKILL.md"
    instruction = repo / "docs/AGENTS.override.md"
    if scenario == "agents-link":
        (repo / ".agents").symlink_to("AGENTS.md")
    elif scenario.startswith(("skill-", "instruction-")):
        file = skill if scenario.startswith("skill-") else instruction
        file.parent.mkdir(parents=True)
        if scenario.endswith("-link"):
            file.symlink_to(repo / "AGENTS.md")
        else:
            file.write_text("# Instructions\n", encoding="utf-8")
            file.chmod(0o755)
    elif scenario.startswith("nested-"):
        folder = {
            "nested-root": "docs/.agents/skills/nested",
            "nested-prefix": ".agents/skills-backup/.agents/skills/nested",
            "nested-in-skill": ".agents/skills/demo/.agents/skills/nested",
        }[scenario]
        nested = repo / folder
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("# Nested instructions\n", encoding="utf-8")
    else:
        count, size = {
            "blob-limit": (1, 128 * 1024 + 1),
            "total-limit": (65, 128 * 1024),
            "count-limit": (1024, 1),
        }[scenario]
        skill.parent.mkdir(parents=True)
        for index in range(count):
            (skill.parent / f"note-{index}.md").write_bytes(b"x" * size)
    output = repo.parent / "candidate"
    result = subprocess.run(  # noqa: S603 - isolated Python test process
        [sys.executable, "-I", str(SNAPSHOT), commit(repo), str(output)],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert expected in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    ("change", "base_drift"),
    [
        ("README.md", False),
        ("README.md", True),
        ("docs/nested/AGENTS.override.md", False),
        ("delete-AGENTS.md", False),
    ],
)
def test_snapshot_scope(snapshot_repo: Path, change: str, base_drift: bool) -> None:
    repo = snapshot_repo
    base = commit(repo)
    if base_drift:
        original = base
        (repo / "AGENTS.md").write_text("# Changed on base\n", encoding="utf-8")
        base = commit(repo)
        git(repo, "switch", "--detach", original)
    if change == "delete-AGENTS.md":
        (repo / "AGENTS.md").unlink()
    else:
        path = repo / change
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# New content\n", encoding="utf-8")
    output = repo.parent / "candidate"
    result = subprocess.run(  # noqa: S603 - isolated Python test process
        [
            sys.executable,
            "-I",
            str(SNAPSHOT),
            commit(repo),
            str(output),
            "--compare",
            base,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    if change == "README.md":
        assert result.stdout.strip() == "skip"
        assert not output.exists()
    else:
        assert result.stdout.strip() == "scan"
        if change == "delete-AGENTS.md":
            assert not (output / "AGENTS.md").exists()
        else:
            assert (output / change).read_bytes() == (repo / change).read_bytes()
