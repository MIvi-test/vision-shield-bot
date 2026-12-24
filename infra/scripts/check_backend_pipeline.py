"""Run Backend integration against disposable, role-provisioned S2 services."""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main():
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker CLI not found")
    project = "backend-pipeline-" + secrets.token_hex(6)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COMPOSE_", "BACKEND_TEST_"))
    }
    contents = (ROOT / "compose.yaml").read_text() + (
        ROOT / "compose.gc.yaml"
    ).read_text()
    for key in re.findall(r"\$\{(\w+):-", contents):
        env.pop(key, None)
    sensitive = re.findall(r"\$\{(\w+):\?", contents)
    for key in sensitive:
        env[key] = secrets.token_hex(24)
    env["COMPOSE_PROGRESS"] = "plain"
    env["RABBITMQ_USER"] = "backend-test-admin"
    overlay: dict[str, dict[str, dict[str, object]]] = {
        "services": {
            name: {"ports": [f"127.0.0.1::{port}"]}
            for name, port in (("postgres", 5432), ("rabbitmq", 5672), ("minio", 9000))
        }
    }
    # Scope locally built images to this run instead of replacing shared tags.
    for name in ("minio", "storage-init"):
        overlay["services"].setdefault(name, {})["image"] = f"{project}-{name}:test"
    for name in ("migrate", "quarantine-gc"):
        overlay["services"][name] = {"image": f"{project}-backend:test"}
    work = ROOT / "tmp/backend-pipeline"
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=project + "-", dir=work) as directory:
        overlay_path = Path(directory) / "ports.json"
        overlay_path.write_text(json.dumps(overlay))
        command = [
            docker,
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            project,
            "-f",
            str(ROOT / "compose.yaml"),
            "-f",
            str(ROOT / "compose.gc.yaml"),
            "-f",
            str(overlay_path),
        ]

        def run(*args, capture=False, timeout=600):
            result = subprocess.run(  # noqa: S603 - fixed Compose arguments, no shell
                command + list(args),
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
            )
            output = result.stdout
            for key in sensitive:
                output = output.replace(env[key], "[redacted]")
            if not capture or result.returncode:
                print(output, end="", flush=True)
            if result.returncode:
                raise RuntimeError(f"Compose {args[0]} failed ({result.returncode})")
            return result.stdout.strip()

        def endpoint(service, port):
            return run("port", service, str(port), capture=True)

        try:
            print("Building isolated storage services", flush=True)
            run("build", "minio", "storage-init", "migrate")
            print("Starting PostgreSQL, RabbitMQ and MinIO", flush=True)
            run(
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                "180",
                "postgres",
                "rabbitmq",
                "minio",
                timeout=240,
            )
            run("run", "--rm", "rabbitmq-init")
            # Observer is test-only; service roles retain the provisioned ACLs.
            run(
                "exec",
                "-T",
                "rabbitmq",
                "rabbitmqctl",
                "set_permissions",
                "-p",
                "pipeline",
                env["RABBITMQ_USER"],
                ".*",
                ".*",
                ".*",
            )
            # Start through the real dependency graph, including both GC roles.
            run("up", "-d", "--no-build", "quarantine-gc")
            run("run", "--rm", "-T", "--no-deps", "quarantine-gc", "--mode", "dry-run")
            env["BACKEND_TEST_PIPELINE"] = "1"
            env["BACKEND_TEST_DATABASE_URL"] = (
                f"postgresql+psycopg://vision_shield:{env['POSTGRES_PASSWORD']}@"
                f"{endpoint('postgres', 5432)}/vision_shield"
            )
            env["BACKEND_TEST_S3_URL"] = "http://" + endpoint("minio", 9000)
            env["BACKEND_TEST_PIPELINE_BROKER"] = endpoint("rabbitmq", 5672)
            print("Running Backend pipeline scenarios", flush=True)
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "tests/test_backend_pipeline.py",
                ],
                cwd=ROOT,
                env=env,
                timeout=180,
                capture_output=True,
                text=True,
            )
            output = result.stdout + result.stderr
            for key in sensitive:
                output = output.replace(env[key], "[redacted]")
            print(output, end="", flush=True)
            if result.returncode:
                raise RuntimeError(f"Pipeline scenarios failed ({result.returncode})")
            logs = run("logs", "--no-log-prefix", "quarantine-gc")
            if '"next_run"' not in logs or '"apply": false' not in logs:
                raise RuntimeError("Scheduled GC did not start in dry-run mode")
        finally:
            run("down", "-v", "--remove-orphans", timeout=120)
            # Built images belong only to this run, not to the user's stack.
            subprocess.run(  # noqa: S603 - only generated test image names
                [
                    docker,
                    "image",
                    "rm",
                    f"{project}-backend:test",
                    f"{project}-minio:test",
                    f"{project}-storage-init:test",
                ],
                check=False,
                capture_output=True,
            )


if __name__ == "__main__":
    main()
