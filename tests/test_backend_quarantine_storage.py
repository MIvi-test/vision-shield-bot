import io
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import boto3
import pytest
from backend.quarantine import quarantine_client
from botocore.config import Config
from botocore.exceptions import ClientError


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.invalid:9000",
        "https://user@host",
        "https://host/path",
        "file:///tmp/x",
    ],
)
def test_storage_rejects_unsafe_endpoint(monkeypatch, url):
    monkeypatch.setenv("BACKEND_QUARANTINE_ENDPOINT", url)
    monkeypatch.setenv("BACKEND_QUARANTINE_ACCESS_KEY", "pipeline-fetch")
    monkeypatch.setenv("BACKEND_QUARANTINE_SECRET_KEY", secrets.token_urlsafe(24))
    with pytest.raises(ValueError):
        quarantine_client()


def test_s3_request_uses_conditional_write(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers.get("If-None-Match"), data))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setenv(
        "BACKEND_QUARANTINE_ENDPOINT", f"http://127.0.0.1:{server.server_port}"
    )
    monkeypatch.setenv("BACKEND_QUARANTINE_ACCESS_KEY", "pipeline-fetch")
    monkeypatch.setenv("BACKEND_QUARANTINE_SECRET_KEY", secrets.token_urlsafe(24))
    client = quarantine_client()
    try:
        client.put_object(
            Bucket="quarantine",
            Key="test/file",
            Body=io.BytesIO(b"image"),
            ContentLength=5,
            ContentType="application/octet-stream",
            IfNoneMatch="*",
        )
        assert requests == [("/quarantine/test/file", "*", b"image")]
    finally:
        client.close()
        server.shutdown()
        worker.join(timeout=3)
        server.server_close()


def test_write_once_against_minio(monkeypatch):
    endpoint = os.getenv("BACKEND_TEST_S3_URL")
    if not endpoint:
        pytest.skip("Нужен изолированный BACKEND_TEST_S3_URL")
    access = os.environ["BACKEND_TEST_S3_ACCESS_KEY"]
    secret = os.environ["BACKEND_TEST_S3_SECRET_KEY"]
    monkeypatch.setenv("BACKEND_QUARANTINE_ENDPOINT", endpoint)
    monkeypatch.setenv("BACKEND_QUARANTINE_ACCESS_KEY", access)
    monkeypatch.setenv("BACKEND_QUARANTINE_SECRET_KEY", secret)
    client = quarantine_client()
    admin = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(proxies={}, s3={"addressing_style": "path"}),
    )
    admin.create_bucket(Bucket="quarantine")
    key = f"test/{uuid4()}"

    def put(data):
        return client.put_object(
            Bucket="quarantine",
            Key=key,
            Body=io.BytesIO(data),
            ContentLength=len(data),
            ContentType="application/octet-stream",
            IfNoneMatch="*",
        )

    try:
        put(b"first")
        with pytest.raises(ClientError):
            put(b"second")
        response = admin.get_object(Bucket="quarantine", Key=key)
        try:
            assert response["Body"].read() == b"first"
        finally:
            response["Body"].close()
    finally:
        admin.delete_object(Bucket="quarantine", Key=key)
        client.close()
        admin.close()
