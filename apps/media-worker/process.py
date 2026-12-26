"""Read one immutable original, run the decoder and persist the JPEG."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

HERE = Path(__file__).resolve().parent


class ObjectFailure(Exception):
    pass


def client_error(exc: ClientError) -> str:
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status == 403:
        return "ACCESS_DENIED"
    if status == 404:
        return "OBJECT_NOT_FOUND"
    return "STORAGE_UNAVAILABLE"


def fetch(storage, source: dict, target: Path, limit: int):
    result = storage.get_object(Bucket=source["bucket"], Key=source["key"])
    digest = hashlib.sha256()
    size = 0
    with result["Body"] as body, target.open("wb") as stream:
        if result["ContentLength"] > limit:
            raise ObjectFailure("OBJECT_HASH_MISMATCH")
        while chunk := body.read(min(65536, limit + 1 - size)):
            size += len(chunk)
            if size > limit:
                raise ObjectFailure("OBJECT_HASH_MISMATCH")
            digest.update(chunk)
            stream.write(chunk)
    if size != source["size_bytes"] or digest.hexdigest() != source["sha256"]:
        raise ObjectFailure("OBJECT_HASH_MISMATCH")


def encode(payload: dict, storage, work: Path) -> dict:
    profile = payload["media_profile"]
    limit = profile["input"]["max_file_bytes"]
    if payload["source"]["size_bytes"] > limit:
        return {"reason": "FILE_TOO_LARGE", "detected_format": "unknown"}
    profile_path, source, clean = (
        work / name for name in ("profile.json", "original", "clean.jpg")
    )
    profile_path.write_text(json.dumps(profile), encoding="utf-8")
    fetch(storage, payload["source"], source, limit)
    try:
        child = subprocess.run(  # noqa: S603 - fixed Python executable and decoder path
            [
                sys.executable,
                str(HERE / "decode.py"),
                str(profile_path),
                str(source),
                str(clean),
            ],
            env={},
            capture_output=True,
            check=True,
            timeout=profile["decode"]["timeout_ms"] / 1000,
        )
    except subprocess.TimeoutExpired:
        return {"reason": "DECODE_LIMIT_EXCEEDED", "detected_format": "unknown"}
    result = json.loads(child.stdout)
    if "reason" in result:
        return result
    target = payload["target"]
    with clean.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = clean.stat().st_size
        stream.seek(0)
        try:
            storage.put_object(
                Bucket=target["bucket"],
                Key=target["key"],
                ContentType="image/jpeg",
                IfNoneMatch="*",
                Body=stream,
            )
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
            # One immutable key is reserved per operation. Redelivery with
            # the same profiled encoder regenerates the same bytes and digest.
    return {
        "original": result["original"],
        "sanitized": {
            **target,
            "format": "jpeg",
            "sha256": digest,
            "size_bytes": size,
            "width": result["width"],
            "height": result["height"],
        },
    }


def main():
    payload = json.load(sys.stdin)
    storage = boto3.client(
        "s3",
        endpoint_url=os.environ["MEDIA_STORAGE_ENDPOINT"],
        aws_access_key_id="pipeline-media",
        aws_secret_access_key=os.environ["MEDIA_STORAGE_PASSWORD"],
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            proxies={},
            connect_timeout=3,
            read_timeout=3,
            retries={"total_max_attempts": 1},
        ),
    )
    try:
        result = encode(payload, storage, Path(sys.argv[1]))
    except ObjectFailure as exc:
        result = {"error": str(exc)}
    except ClientError as exc:
        result = {"error": client_error(exc)}
    except BotoCoreError:
        result = {"error": "STORAGE_UNAVAILABLE"}
    except OSError, ValueError, subprocess.CalledProcessError:
        result = {"error": "INTERNAL"}
    finally:
        storage.close()
    print(json.dumps(result))


if __name__ == "__main__":
    main()
