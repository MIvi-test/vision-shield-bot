FROM python:3.12.16-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d

COPY requirements.lock /opt/audit/requirements.lock
RUN python -m pip --isolated install --disable-pip-version-check --no-cache-dir \
    --only-binary=:all: --require-hashes -r /opt/audit/requirements.lock

COPY policy.toml scan_skills.py /opt/audit/
RUN python -I /opt/audit/scan_skills.py --help && skillspector --version
USER 65534:65534
ENTRYPOINT ["python", "-I", "/opt/audit/scan_skills.py"]
