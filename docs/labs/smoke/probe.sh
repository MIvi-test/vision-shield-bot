#!/usr/bin/env bash
# A separate DNS microbenchmark on a disposable internal network, Linux cgroup v2.
set -euo pipefail
network_name="smoke-probe-$(python3 -c 'import secrets; print(secrets.token_hex(6))')"
network=$(docker network create --internal "$network_name")
cleanup() {
    docker network rm "$network" >/dev/null
}
trap cleanup EXIT
# Use the same Alpine userspace as the storage probe. No MinIO client is needed.
base=$(awk '/^FROM alpine:/ {print $2}' infra/storage/Dockerfile)
probe=$(PYTHONPATH=infra/scripts python3 -c 'from smoke_pipeline import DNS_CHECK; print(DNS_CHECK)')
run_probe() {
    docker run --rm --network "$network" --cpus 1 --memory 768m --memory-swap 768m \
        --read-only --cap-drop ALL --user 10001:10001 --security-opt no-new-privileges \
        --add-host rabbitmq:127.0.0.1 -i "$base" sh -eu
}
for mode in A B; do
    echo "$mode"
    {
        cat <<'SH'
stats() {
    date +%s
    grep -E '^(usage_usec|nr_throttled|throttled_usec) ' /sys/fs/cgroup/cpu.stat
    grep '^some ' /sys/fs/cgroup/cpu.pressure
    grep -E '^(max|oom_kill) ' /sys/fs/cgroup/memory.events
}
stats
SH
        if [[ $mode == A ]]; then
            git show f4f76f8a09e65f7c34719de67ed745db100feae7:infra/scripts/smoke_pipeline.py | grep '^! getent hosts '
        else
            printf '%s\n' "$probe"
        fi
        echo stats
    } | run_probe
done
