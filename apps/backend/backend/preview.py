"""Read and verify only worker-produced sanitized objects."""

import hashlib
import re

MAX_PREVIEW_BYTES = 16 * 1024 * 1024


def read_preview(
    client, *, key: str, expected_sha256: str, expected_size: int
) -> bytes:
    if (
        not key.startswith("submissions/")
        or not key.endswith(".jpg")
        or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
        or isinstance(expected_size, bool)
        or not 1 <= expected_size <= MAX_PREVIEW_BYTES
    ):
        raise ValueError("Invalid preview metadata")
    response = client.get_object(Bucket="sanitized", Key=key)
    body = response["Body"]
    try:
        if response.get("ContentLength") != expected_size:
            raise ValueError("Preview size mismatch")
        chunks, size, digest = [], 0, hashlib.sha256()
        while chunk := body.read(min(65536, expected_size + 1 - size)):
            size += len(chunk)
            if size > expected_size:
                raise ValueError("Preview too large")
            digest.update(chunk)
            chunks.append(chunk)
        if size != expected_size or digest.hexdigest() != expected_sha256:
            raise ValueError("Preview integrity mismatch")
        return b"".join(chunks)
    finally:
        body.close()
