"""Scan a manifest-bound collection without invoking skill code."""

import argparse
import hashlib
import html
import json
import os
import re
import stat
import subprocess
import tempfile
import tomllib
import unicodedata
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

POLICY_PATH = Path(__file__).with_name("policy.toml")
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
PATH_PART = re.compile(r"[\w-]+(?:\.[\w-]+)*", re.ASCII)
VERSION = re.compile(r"\d+\.\d+\.\d+")
SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
MAX_FILE_BYTES = 128 * 1024
MAX_FILES = 32
MAX_SKILLS = 32
MAX_REPORT_BYTES = 4 * 1024 * 1024
INSTRUCTION_NAMES = {"AGENTS.md", "AGENTS.override.md"}


class AuditError(ValueError):
    """The input, scanner, or finding policy prevented admission."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AuditError(message)


def read_regular(path: Path, limit: int) -> bytes:
    with open(
        path,
        "rb",
        opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
    ) as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode), "Expected a regular file")
        require(
            not info.st_mode & 0o111 and info.st_nlink == 1, "Executable or linked file"
        )
        require(info.st_size <= limit, "File exceeds size limit")
        data = stream.read(limit + 1)
        require(len(data) <= limit, "File grew past size limit")
        return data


def is_package_file(path: str, variant: str) -> bool:
    parts = path.split("/")
    if not all(PATH_PART.fullmatch(part) for part in parts):
        return False
    if path == "agents/openai.yaml" and variant == "original":
        return True
    return path.endswith(".md") and (
        len(parts) == 1 or parts[0] in {"references", "assets"}
    )


def load_lock(path: Path, scope: str, variant: str) -> dict[str, dict[str, str]]:
    lock = json.loads(read_regular(path, MAX_FILE_BYTES))
    require(lock["schema"] == 1 and isinstance(lock["skills"], list), "Invalid lock")
    names = set()
    packages = {}
    for skill in lock["skills"]:
        name = skill["name"]
        require(
            NAME.fullmatch(name) is not None and name not in names,
            "Invalid or duplicate skill name",
        )
        names.add(name)
        require(
            skill["installation"] in {"repository", "global"}
            and REVISION.fullmatch(skill["upstream_commit"]) is not None
            and VERSION.fullmatch(skill["scanner_version"]) is not None
            and re.fullmatch(
                r"https://github\.com/[\w.-]+/[\w.-]+", skill["repository"]
            )
            is not None
            and all(PATH_PART.fullmatch(p) for p in skill["upstream_path"].split("/"))
            and bool(skill["license"].strip())
            and bool(skill["author"].strip())
            and DIGEST.fullmatch(skill["upstream_license_sha256"]) is not None
            and isinstance(skill["local_changes"], list)
            and all(
                isinstance(change, str) and change.strip()
                for change in skill["local_changes"]
            ),
            f"Missing or invalid provenance for {name}",
        )
        for form in ("original", "adapted"):
            hashes = skill[f"{form}_sha256"]
            require(
                isinstance(hashes, dict)
                and "SKILL.md" in hashes
                and len(hashes) <= MAX_FILES
                and all(
                    is_package_file(filename, form) and DIGEST.fullmatch(digest)
                    for filename, digest in hashes.items()
                ),
                f"Invalid file inventory for {name} ({form})",
            )
        require(
            "LICENSE.md" in skill["adapted_sha256"],
            f"Missing license notice for {name}",
        )
        if skill["installation"] == scope:
            package_name = (
                skill["upstream_path"].rsplit("/", 1)[-1]
                if variant == "original"
                else name
            )
            require(
                NAME.fullmatch(package_name) is not None
                and package_name not in packages,
                f"Invalid or duplicate package directory for {name}",
            )
            packages[package_name] = skill[f"{variant}_sha256"]

    require(0 < len(packages) <= MAX_SKILLS, f"Invalid skill count for {scope} scope")
    return packages


def stage_package(
    source: Path, destination: Path, expected: dict[str, str], variant: str
) -> None:
    require(source.is_dir() and not source.is_symlink(), "Invalid skill directory")
    actual = set()
    allowed_dirs = {
        str(parent)
        for filename in expected
        for parent in Path(filename).parents
        if parent != Path(".")
    }
    for path in source.rglob("*"):
        relative = path.relative_to(source).as_posix()
        require(not path.is_symlink(), f"Symbolic link in {source.name}: {relative}")
        if path.is_dir():
            require(relative in allowed_dirs, f"Unexpected directory: {relative}")
            continue
        require(
            relative in expected and is_package_file(relative, variant),
            f"Unexpected file: {relative}",
        )
        data = read_regular(path, MAX_FILE_BYTES)
        require(
            hashlib.sha256(data).hexdigest() == expected[relative],
            f"SHA-256 mismatch: {source.name}/{relative}",
        )
        check_text(data, f"{source.name}/{relative}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        actual.add(relative)
    require(actual == expected.keys(), f"Missing locked files for {source.name}")


def check_text(data: bytes, label: str) -> None:
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AuditError(f"Invalid UTF-8 in {label}") from exc
    require(
        "<!--" not in content
        and all(
            char in "\t\r\n" or unicodedata.category(char) not in {"Cc", "Cf"}
            for char in content
        ),
        f"Hidden markup or control characters in {label}",
    )


def check_completeness(
    report: dict[str, Any],
    name: str,
    files: dict[str, str],
    scanner_version: str,
    variant: str,
    file_input: Path | None,
) -> None:
    metadata = report["metadata"]
    if file_input is None:
        require(report["skill"]["name"] == name, "Scan name does not match package")
    else:
        origin = report["skill"]["origin"]
        require(
            origin["type"] == "file" and origin["source"] == str(file_input),
            "Scan origin does not match the instruction file",
        )
    require(
        metadata["skillspector_version"] == scanner_version
        and metadata["llm_requested"] is False
        and metadata["has_executable_scripts"] is False,
        "Unexpected scanner version or analysis mode",
    )
    coverage = report["analysis_completeness"]
    status = coverage["status"]
    allowed_status = (
        {"complete", "complete_with_caveats"} if variant == "original" else {"complete"}
    )
    require(
        report["execution_successful"] is True
        and coverage["execution_successful"] is True
        and coverage["is_complete"] is True
        and status in allowed_status
        and coverage["coverage_percent"] == 100
        and coverage["total_components"] == len(files)
        and coverage["fully_inspected_files"] == len(files)
        and coverage["partially_inspected_files"] == 0
        and coverage["entirely_uninspected_files"] == 0
        and coverage["scope_exclusions"] == []
        and coverage["limitations"] == [],
        "Execution failed or file coverage is incomplete",
    )
    caveats = coverage["ledger_exceptions"]
    require(
        caveats == []
        or (
            variant == "original"
            and status == "complete_with_caveats"
            and isinstance(caveats, list)
            and all(
                item["phase"] == "reference_resolution"
                and item["reason_code"] == "reference_missing"
                and item["fatal"] is False
                for item in caveats
            )
        ),
        "Unresolved analysis caveats",
    )
    components = report["components"]
    require(
        len(components) == len(files)
        and {part["path"] for part in components} == files.keys()
        and all(part["executable"] is False for part in components),
        "Scanner component inventory differs from the locked files",
    )


def check_findings(
    report: dict[str, Any],
    name: str,
    files: dict[str, str],
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    assessments = []
    issues = report["issues"]
    require(isinstance(issues, list), "Invalid findings list")
    require(
        report["suppressed"] == [] and report["suppressed_count"] == 0,
        "Scanner suppressed findings before project policy",
    )
    risk = report["risk_assessment"]
    require(
        risk["max_issue_severity"] in ("NONE", *SEVERITIES)
        and risk["severity"] in SEVERITIES
        and risk["recommendation"] in {"SAFE", "CAUTION", "DO_NOT_INSTALL"},
        "Unknown risk assessment",
    )
    today = datetime.now(UTC).date()
    for issue in issues:
        level = issue["severity"]
        category = issue["category"]
        filename = issue["location"]["file"]
        line = issue["location"]["start_line"]
        fingerprint = issue["match_fingerprint"]
        rule = issue["id"]
        require(
            level in SEVERITIES
            and isinstance(category, str)
            and filename in files
            and isinstance(line, int)
            and line > 0
            and re.fullmatch(r"[A-Za-z0-9_.-]+", rule) is not None
            and DIGEST.fullmatch(fingerprint) is not None,
            "Malformed finding or finding outside the inspected package",
        )
        if level in {"HIGH", "CRITICAL"} or category in policy["blocked_categories"]:
            decision = "blocked"
        elif level == "MEDIUM":
            decision = "Dev1 review required"
            for exception in policy["exceptions"]:
                if (
                    exception["skill"] == name
                    and exception["path"] == filename
                    and exception["sha256"] == files[filename]
                    and exception["line"] == line
                    and exception["rule"] == rule
                    and exception["fingerprint"] == fingerprint
                    and exception["owner"] == "Dev1"
                    and exception["reason"].strip()
                    and exception["review_by"] >= today
                ):
                    decision = "reviewed false positive"
                    break
        else:
            decision = "recorded for applicability review"
        assessments.append(
            {
                "severity": level,
                "rule": rule,
                "file": filename,
                "line": line,
                "decision": decision,
            }
        )
    observed = {item["severity"] for item in assessments}
    highest = next(
        (level for level in reversed(SEVERITIES) if level in observed), "NONE"
    )
    require(
        highest == risk["max_issue_severity"], "Finding severities are inconsistent"
    )
    return assessments


def scan(
    scanner: str, package: Path, work: Path, result: dict[str, Any]
) -> dict[str, Any]:
    output = work / "scan.json"
    output.unlink(missing_ok=True)
    env = {"HOME": str(work), "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    completed = subprocess.run(  # noqa: S603 - fixed scanner arguments, no shell
        [
            scanner,
            "scan",
            "--no-llm",
            "--fail-on-incomplete",
            "--format",
            "json",
            "--output",
            str(output),
            "--",
            str(package),
        ],
        env=env,
        cwd=work,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    result["exit_code"] = completed.returncode
    require(completed.returncode in {0, 1}, "SkillSpector execution error")
    raw = json.loads(read_regular(output, MAX_REPORT_BYTES))
    result["skillspector"] = raw
    return raw


def run_audit(args: argparse.Namespace, result: dict[str, Any]) -> None:
    policy = tomllib.loads(POLICY_PATH.read_text(encoding="utf-8"))
    require(policy["schema"] == 1, "Unknown policy schema")
    result["scanner_version"] = policy["scanner_version"]
    packages = load_lock(args.lock, args.scope, args.variant)
    require(
        args.skills_dir.is_dir() and not args.skills_dir.is_symlink(),
        "Invalid skill collection directory",
    )
    if args.scope == "repository":
        require(
            {path.name for path in args.skills_dir.iterdir()} == packages.keys(),
            "Repository skill directories differ from the lock",
        )
    result["expected_skills"] = len(packages)
    targets: list[tuple[str, Path, dict[str, str] | None]] = [
        (name, args.skills_dir / name, files)
        for name, files in sorted(packages.items())
    ]
    if instruction_root := args.instructions_dir:
        require(
            instruction_root.is_dir() and not instruction_root.is_symlink(),
            "Invalid instruction snapshot directory",
        )
        targets.extend(
            (path.relative_to(instruction_root).as_posix(), path, None)
            for path in sorted(instruction_root.rglob("AGENTS*.md"))
            if path.name in INSTRUCTION_NAMES
        )
    result["expected_instructions"] = len(targets) - len(packages)
    with tempfile.TemporaryDirectory(prefix="skill-audit-") as directory:
        work = Path(directory)
        for name, source, files in targets:
            entry: dict[str, Any] = {"name": name, "complete": False, "findings": []}
            collection = "instructions" if files is None else "skills"
            result[collection].append(entry)
            try:
                file_input = None
                if files is None:
                    data = read_regular(source, MAX_FILE_BYTES)
                    check_text(data, name)
                    digest = hashlib.sha256(data).hexdigest()
                    entry["sha256"] = digest
                    files = {source.name: digest}
                    target = work / source.name
                    target.write_bytes(data)
                    file_input = target
                else:
                    target = work / name
                    stage_package(source, target, files, args.variant)
                report = scan(args.scanner, target, work, entry)
                check_completeness(
                    report,
                    name,
                    files,
                    policy["scanner_version"],
                    args.variant,
                    file_input,
                )
                entry["complete"] = True
                entry["findings"] = check_findings(report, name, files, policy)
                entry["findings_valid"] = True
                risk = report["risk_assessment"]
                require(
                    entry["exit_code"] == 0
                    and risk["recommendation"] != "DO_NOT_INSTALL"
                    and risk["severity"] not in {"HIGH", "CRITICAL"},
                    "Scanner returned a blocking status",
                )
                entry["passed"] = all(
                    finding["decision"] not in {"blocked", "Dev1 review required"}
                    for finding in entry["findings"]
                )
            except (AuditError, OSError, subprocess.TimeoutExpired) as exc:
                entry["error"] = str(exc)
            except (KeyError, TypeError, ValueError) as exc:
                entry["error"] = (
                    f"Unknown or invalid scanner report ({type(exc).__name__})"
                )
    result["passed"] = all(
        entry.get("passed", False)
        for entry in result["skills"] + result["instructions"]
    )


def write_reports(destination: Path, result: dict[str, Any]) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "report.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    skills = result["skills"]
    instructions = result["instructions"]
    complete = sum(entry["complete"] for entry in skills)
    complete_instructions = sum(entry["complete"] for entry in instructions)
    counts = Counter(
        item["severity"]
        for entry in skills + instructions
        for item in entry["findings"]
    )
    lines = [
        "# Skill Security Audit",
        "",
        f"Status **{'passed' if result['passed'] else 'blocked'}**",
        f"Scanner NVIDIA SkillSpector **{result.get('scanner_version', 'unknown')}**",
        f"Mode **{result['audit_mode']}**",
        f"Candidate SHA `{result.get('candidate_sha') or 'local input'}`",
        f"Auditor SHA `{result.get('auditor_sha') or 'local input'}`",
        f"Complete skill scans **{complete}/{result.get('expected_skills', 0)}**",
        f"Complete instruction scans "
        f"**{complete_instructions}/{result.get('expected_instructions', 0)}**",
        "",
        "| Critical | High | Medium | Low |",
        "| ---: | ---: | ---: | ---: |",
        "| " + " | ".join(str(counts[level]) for level in reversed(SEVERITIES)) + " |",
        "",
    ]
    if result.get("error"):
        lines.append(format_error(result["error"]))
    for skill in skills + instructions:
        lines.extend(["", f"## <code>{html.escape(skill['name'])}</code>", ""])
        if skill.get("error"):
            lines.append(format_error(skill["error"]))
        lines.extend(
            f"- {item['severity']} {item['rule']} at "
            f"`{item['file']}:{item['line']}` • {item['decision']}"
            for item in skill["findings"]
        )
        if skill["complete"] and not skill.get("error") and not skill["findings"]:
            coverage = skill["skillspector"]["analysis_completeness"]
            lines.append(f"Static scan with zero findings ({coverage['status']}).")
    (destination / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    sarif = destination / "report.sarif"
    sarif.unlink(missing_ok=True)
    if (
        result["scope"] == "repository"
        and result["variant"] == "adapted"
        and skills
        and all(entry.get("findings_valid") for entry in skills + instructions)
    ):
        sarif.write_text(
            json.dumps(sarif_report(result), indent=2) + "\n", encoding="utf-8"
        )


def format_error(error: str) -> str:
    return "<pre>" + html.escape(error[:500]) + "</pre>"


def sarif_report(result: dict[str, Any]) -> dict[str, Any]:
    levels = {"LOW": "note", "MEDIUM": "warning", "HIGH": "error", "CRITICAL": "error"}
    scores = {"LOW": "2.0", "MEDIUM": "5.0", "HIGH": "8.0", "CRITICAL": "9.5"}
    rules = {}
    findings = []
    targets = [
        (f".agents/skills/{skill['name']}", skill) for skill in result["skills"]
    ] + [(None, entry) for entry in result["instructions"]]
    for prefix, skill in targets:
        for item in skill["findings"]:
            if item["decision"] == "reviewed false positive":
                continue
            severity = item["severity"]
            rule = f"{item['rule']}/{severity}"
            rules[rule] = {
                "id": rule,
                "properties": {"security-severity": scores[severity]},
            }
            location = {
                "artifactLocation": {
                    "uri": f"{prefix}/{item['file']}" if prefix else skill["name"]
                },
                "region": {"startLine": item["line"]},
            }
            findings.append(
                {
                    "ruleId": rule,
                    "level": levels[severity],
                    "message": {"text": f"{severity} finding {item['rule']}"},
                    "locations": [{"physicalLocation": location}],
                }
            )
    driver = {
        "name": "NVIDIA SkillSpector",
        "version": result["scanner_version"],
        "informationUri": "https://github.com/NVIDIA/SkillSpector",
        "rules": list(rules.values()),
    }
    return {
        "version": "2.1.0",
        "runs": [{"tool": {"driver": driver}, "results": findings}],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skills-dir", type=Path, required=True)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--scope", choices=("repository", "global"), default="repository"
    )
    parser.add_argument("--variant", choices=("original", "adapted"), default="adapted")
    parser.add_argument("--scanner", default="/usr/local/bin/skillspector")
    parser.add_argument("--instructions-dir", type=Path)
    parser.add_argument(
        "--audit-mode",
        choices=("local", "trusted-base", "candidate-branch"),
        default="local",
    )
    parser.add_argument("--candidate-sha")
    parser.add_argument("--auditor-sha")
    args = parser.parse_args()
    if args.audit_mode != "local":
        if (
            not all(
                value and REVISION.fullmatch(value)
                for value in (args.candidate_sha, args.auditor_sha)
            )
            or args.instructions_dir is None
        ):
            parser.error("CI audits require both full SHAs and an instruction snapshot")
    elif args.candidate_sha or args.auditor_sha:
        parser.error("Use a CI audit mode to supply commit SHAs")
    if args.instructions_dir is not None and (
        args.scope != "repository" or args.variant != "adapted"
    ):
        parser.error("Instructions are checked alongside adapted repository skills")
    result: dict[str, Any] = {
        "schema": 1,
        "scope": args.scope,
        "variant": args.variant,
        "audit_mode": args.audit_mode,
        "candidate_sha": args.candidate_sha,
        "auditor_sha": args.auditor_sha,
        "passed": False,
        "skills": [],
        "instructions": [],
    }
    try:
        run_audit(args, result)
    except (AuditError, OSError) as exc:
        result["error"] = str(exc)
    except (KeyError, TypeError, ValueError) as exc:
        result["error"] = f"Unknown or invalid lock or policy ({type(exc).__name__})"
    write_reports(args.output, result)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
