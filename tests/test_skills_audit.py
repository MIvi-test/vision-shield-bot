"""Regression cases for the skills admission gate, with no scanner dependency."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

AUDIT = Path(__file__).resolve().parents[1] / "infra/security/skills/scan_skills.py"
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
    if scenario == "tampered":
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
    result = subprocess.run(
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
