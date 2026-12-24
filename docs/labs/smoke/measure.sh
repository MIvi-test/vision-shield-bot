#!/usr/bin/env bash
# Run from the repository root. Print only timings and probe outcomes.
set -euo pipefail
export LC_ALL=C
baseline=f4f76f8a09e65f7c34719de67ed745db100feae7
lab=$(mktemp -d)
tag="smoke-lab-$(basename "$lab" | tr '[:upper:]' '[:lower:]')"
cleanup() {
    docker image rm "$tag-storage:lab" "$tag-minio:lab" >/dev/null 2>&1 || true
    rm -rf -- "$lab"
}
trap cleanup EXIT
git archive "$baseline" compose.yaml infra/storage infra/rabbitmq infra/scripts/smoke_pipeline.py | tar -xf - -C "$lab"
sed -i "s/vision-shield-storage-client:local/$tag-storage:lab/g; s/vision-shield-minio:local/$tag-minio:lab/g" "$lab/compose.yaml"
cp "$lab/infra/scripts/smoke_pipeline.py" "$lab/A"
cp infra/scripts/smoke_pipeline.py "$lab/B"
cd "$lab"
# The two markers enclose the DNS block in either version.
for version in A B; do
    sed -i '/^if nc -w 2 /a echo "dns-start $STORAGE_ROLE $(date +%s)"' "$version"
    sed -i '/^awk .*00000000/i echo "dns-end $STORAGE_ROLE $(date +%s)"' "$version"
done
printf 'run,version,media_dns_s,cv_dns_s,total_s\n'
index=0
for version in A B B A A B; do
    index=$((index+1))
    cp "$version" infra/scripts/smoke_pipeline.py
    python3 - "$version" "$index" <<'PY'
import subprocess
import sys
import time

index = sys.argv[2]
start = time.monotonic()
run = subprocess.run([sys.executable, "infra/scripts/smoke_pipeline.py"],
                     capture_output=True, text=True)
elapsed = time.monotonic() - start
if run.returncode:
    sys.exit(f"run {index} failed, no timing recorded. Run smoke_pipeline.py separately.")
times = {}
for line in run.stdout.splitlines():
    if line.startswith(("dns-start ", "dns-end ")):
        marker, role, timestamp = line.split()
        times[marker, role] = int(timestamp)
durations = [times["dns-end", role] - times["dns-start", role] for role in ("media", "cv")]
print(index, sys.argv[1], *durations, f"{elapsed:.3f}", sep=",")
PY
done
