"""Exercise S2-01 in a disposable Compose project with synthetic credentials."""

import os
import re
import secrets
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

DNS_CHECK = """
# Check DNS itself before interpreting negative lookups on the internal network.
getent hosts rabbitmq >/dev/null
check_hidden() {
    if getent hosts "$1" >/dev/null; then
        echo "Unexpected DNS visibility: $1" >&2
        return 1
    else
        # Alpine getent returns 2 for an absent key. Other errors must fail.
        test "$?" -eq 2
    fi
}
check_hidden postgres & pg=$!
check_hidden redis & redis=$!
check_hidden max-emulator & emulator=$!
wait "$pg"
wait "$redis"
wait "$emulator"
"""

WORKER_CHECK = (
    """
set -eu
test "$(id -u)" != 0
test ! -S /var/run/docker.sock
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
awk '$2=="/" && $4 ~ /^ro,/ {found=1} END {exit !found}' /proc/mounts
test -z "$(env | cut -d= -f1 | grep -Ei 'postgres|database_url|max_.*token' || true)"
test "$(cat /sys/fs/cgroup/pids.max)" = 128
read -r quota period </sys/fs/cgroup/cpu.max
test "$quota" = "$period"
case "$STORAGE_ROLE" in
    media) expected_memory=805306368 ;;
    cv) expected_memory=3221225472 ;;
    *) exit 1 ;;
esac
memory_limit=$(cat /sys/fs/cgroup/memory.max)
test "$memory_limit" = "$expected_memory"
test "$(cat /sys/fs/cgroup/memory.swap.max)" = 0
echo "$STORAGE_ROLE probe: memory.max=$memory_limit, memory.swap.max=0"
nc -w 3 rabbitmq 5672 </dev/null
if nc -w 2 "$DB_ADDRESS" 5432 </dev/null; then exit 1; fi
"""
    + DNS_CHECK
    + """
awk '$2=="00000000" {exit 1}' /proc/net/route
"""
)

# Read and write an existing synthetic key so missing objects cannot mask an ACL error.
OBJECT_CHECK = """
set -eu
export MC_CONFIG_DIR=/tmp/mc
mc alias set role http://minio:9000 "pipeline-$STORAGE_ROLE" "$STORAGE_PASSWORD" --api S3v4 >/dev/null
deny() {
    if "$@" >/tmp/response 2>&1; then exit 1; fi
    grep -Eiq 'AccessDenied|access denied|insufficient permissions' /tmp/response || { cat /tmp/response; exit 1; }
}
echo "Checking storage access for $STORAGE_ROLE"
for bucket in quarantine sanitized; do
    key="role/$bucket/submissions/smoke"
    case "$STORAGE_ROLE/$bucket" in
        fetch/quarantine|media/sanitized) echo synthetic | mc pipe "$key" ;;
        *) echo synthetic | deny mc --json pipe "$key" ;;
    esac
    case "$STORAGE_ROLE/$bucket" in
        media/quarantine|cv/sanitized|api/sanitized|publisher/sanitized)
            test "$(mc cat "$key")" = synthetic ;;
        *) deny mc --json cat "$key" ;;
    esac
done
"""


def main():
    project = "pipeline-smoke-" + secrets.token_hex(6)
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMPOSE_")}
    command = [
        "docker",
        "compose",
        "--env-file",
        "/dev/null",
        "-p",
        project,
    ]
    contents = (ROOT / "compose.yaml").read_text()
    for key in re.findall(r"\$\{(\w+):-", contents):
        env.pop(key, None)
    for key in re.findall(r"\$\{(\w+):\?", contents):
        env[key] = secrets.token_hex(24)
    env["COMPOSE_PROGRESS"] = "plain"

    def run(*args, **kwargs):
        return subprocess.run(
            command + list(args), cwd=ROOT, env=env, check=True, **kwargs
        )

    try:
        run("build", "minio", "storage-init")
        run("up", "-d", "--wait", "postgres", "redis", "rabbitmq", "minio")
        env["DB_ADDRESS"] = run(
            "exec", "-T", "postgres", "hostname", "-i", capture_output=True, text=True
        ).stdout.split()[0]
        run("run", "--rm", "rabbitmq-init")
        for _ in range(2):
            run("run", "--rm", "storage-init")
        run(
            "exec",
            "-T",
            "redis",
            "sh",
            "-ec",
            'redis-cli ping | grep -q NOAUTH && REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping | grep -qx PONG',
        )
        for role in ("fetch", "media", "cv", "api", "publisher"):
            if role in ("media", "cv"):
                run(
                    "run",
                    "--rm",
                    "-e",
                    "DB_ADDRESS",
                    role + "-probe",
                    "-ec",
                    WORKER_CHECK + OBJECT_CHECK,
                )
            else:
                env["STORAGE_ROLE"] = role
                env["STORAGE_PASSWORD"] = env["MINIO_" + role.upper() + "_PASSWORD"]
                run(
                    "run",
                    "--rm",
                    "-e",
                    "STORAGE_ROLE",
                    "-e",
                    "STORAGE_PASSWORD",
                    "--entrypoint",
                    "sh",
                    "storage-init",
                    "-ec",
                    OBJECT_CHECK,
                )
    finally:
        run("down", "-v", "--remove-orphans")


if __name__ == "__main__":
    main()
