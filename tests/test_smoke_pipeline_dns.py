"""The worker probe must propagate each lookup failure, including early exits."""

import subprocess

import pytest
from smoke_pipeline import DNS_CHECK


@pytest.mark.parametrize(
    ("host", "code", "success"),
    [
        ("none", 0, True),
        ("rabbitmq", 2, False),
        ("postgres", 0, False),
        ("redis", 0, False),
        ("max-emulator", 0, False),
        ("redis", 127, False),
    ],
)
def test_worker_dns(host, code, success):
    resolver = """
    set -eu
    getent() {
        if [ "$2" = "$HOST" ]; then return "$CODE"; fi
        if [ "$2" = rabbitmq ]; then return 0; fi
        return 2
    }
    """
    result = subprocess.run(  # noqa: S603 - fixed probe and local resolver stub
        ["/bin/sh", "-ec", resolver + DNS_CHECK],
        env={"HOST": host, "CODE": str(code)},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is success, result.stderr
    if not success and code == 0:
        assert host in result.stderr
