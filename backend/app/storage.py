from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from app.config import get_settings


@lru_cache
def get_s3_client() -> Any:
    """boto3 S3 client pointed at MinIO. Built on first use; no network call."""
    s = get_settings()
    return boto3.client(
        "s3",
        endpoint_url=s.minio_endpoint,
        aws_access_key_id=s.minio_access_key,
        aws_secret_access_key=s.minio_secret_key,
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=3,
            read_timeout=3,
            retries={"max_attempts": 1},
        ),
    )


def ensure_bucket(bucket: str | None = None) -> None:
    """Create the bucket if it does not exist. Other errors (auth, network) propagate."""
    name = bucket or get_settings().minio_bucket
    client = get_s3_client()
    try:
        client.head_bucket(Bucket=name)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchBucket", "NotFound"}:
            client.create_bucket(Bucket=name)
        else:
            raise


NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}
MAX_JSON_BYTES = 1024 * 1024
STREAM_CHUNK_BYTES = 64 * 1024


class ObjectNotFound(Exception):
    """The object does not exist in the bucket."""


def _is_missing(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code", "")) in NOT_FOUND_CODES


def head_object(key: str, bucket: str | None = None) -> dict[str, Any]:
    """{"exists": bool, "size": int | None}. Errors other than "not found" propagate."""
    name = bucket or get_settings().minio_bucket
    try:
        head = get_s3_client().head_object(Bucket=name, Key=key)
    except ClientError as exc:
        if _is_missing(exc):
            return {"exists": False, "size": None}
        raise
    return {"exists": True, "size": int(head["ContentLength"])}


def read_json(key: str, bucket: str | None = None) -> Any:
    """Parse a small JSON object. Raises ObjectNotFound, or ValueError if it is not JSON."""
    name = bucket or get_settings().minio_bucket
    try:
        body = get_s3_client().get_object(Bucket=name, Key=key)["Body"]
    except ClientError as exc:
        if _is_missing(exc):
            raise ObjectNotFound(key) from exc
        raise
    try:
        raw = body.read(MAX_JSON_BYTES + 1)
    finally:
        body.close()
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError(f"{key} is larger than {MAX_JSON_BYTES} bytes")
    return json.loads(raw)


@dataclass
class ObjectStream:
    """An object being read: iterate `chunks`, then it is closed."""

    chunks: Iterator[bytes]
    size: int
    content_type: str | None
    close: Callable[[], None] = lambda: None

    def __iter__(self) -> Iterator[bytes]:
        try:
            yield from self.chunks
        finally:
            self.close()


def open_object_stream(key: str, bucket: str | None = None) -> ObjectStream:
    """Start reading an object without loading it. Raises ObjectNotFound."""
    name = bucket or get_settings().minio_bucket
    try:
        response = get_s3_client().get_object(Bucket=name, Key=key)
    except ClientError as exc:
        if _is_missing(exc):
            raise ObjectNotFound(key) from exc
        raise
    body = response["Body"]
    return ObjectStream(
        chunks=body.iter_chunks(STREAM_CHUNK_BYTES),
        size=int(response["ContentLength"]),
        content_type=response.get("ContentType"),
        close=body.close,
    )


def read_object(key: str, max_bytes: int, bucket: str | None = None) -> bytes:
    """The whole object, for files small enough to hold in memory (STEP files, meshes).
    Raises ObjectNotFound, or ValueError if it is larger than max_bytes."""
    name = bucket or get_settings().minio_bucket
    try:
        body = get_s3_client().get_object(Bucket=name, Key=key)["Body"]
    except ClientError as exc:
        if _is_missing(exc):
            raise ObjectNotFound(key) from exc
        raise
    try:
        raw = body.read(max_bytes + 1)
    finally:
        body.close()
    if len(raw) > max_bytes:
        raise ValueError(f"{key} is larger than {max_bytes} bytes")
    return bytes(raw)


def put_object(key: str, data: bytes, content_type: str, bucket: str | None = None) -> None:
    """Store an object (overwriting one with the same key). Errors propagate."""
    name = bucket or get_settings().minio_bucket
    get_s3_client().put_object(Bucket=name, Key=key, Body=data, ContentType=content_type)
