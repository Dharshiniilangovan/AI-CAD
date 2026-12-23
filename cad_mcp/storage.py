"""Artifact storage in MinIO. The S3 client is injected, so tests need no server."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel

from cad_mcp.export import CONTENT_TYPES, ExportedFile, Kind

logger = logging.getLogger(__name__)


class StorageError(RuntimeError):
    """The artifacts could not be stored."""


class Artifact(BaseModel):
    artifact_id: str
    kind: Kind
    filename: str
    object_key: str
    sha256: str
    size_bytes: int


def s3_client_from_env() -> Any:
    """Creating the client opens no connection."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=os.environ.get("MINIO_ENDPOINT", "http://minio:9000"),
        aws_access_key_id=os.environ.get("MINIO_ACCESS_KEY", ""),
        aws_secret_access_key=os.environ.get("MINIO_SECRET_KEY", ""),
        region_name="us-east-1",
        config=Config(
            connect_timeout=3,
            read_timeout=30,
            retries={"max_attempts": 2, "mode": "standard"},
            s3={"addressing_style": "path"},
        ),
    )


class ArtifactStore:
    def __init__(self, client: Any, bucket: str) -> None:
        self._client = client
        self._bucket = bucket
        self._bucket_ready = False

    @classmethod
    def from_env(cls) -> "ArtifactStore":
        return cls(s3_client_from_env(), os.environ.get("MINIO_BUCKET", "cad-artifacts"))

    def ensure_bucket(self) -> None:
        """Idempotent; raises whatever the client raises if MinIO is unreachable."""
        if self._bucket_ready:
            return
        from botocore.exceptions import ClientError

        try:
            self._client.create_bucket(Bucket=self._bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                raise
        self._bucket_ready = True

    def ensure_bucket_in_background(self, retry_seconds: float = 5.0) -> threading.Thread:
        """Keep trying until MinIO answers, without holding up the server."""

        def run() -> None:
            wait = threading.Event()
            while True:
                try:
                    self.ensure_bucket()
                    logger.info("bucket %s is ready", self._bucket)
                    return
                except Exception as exc:  # any failure here only means "not yet"
                    logger.warning("bucket %s not ready, retrying: %s", self._bucket, exc)
                wait.wait(retry_seconds)

        thread = threading.Thread(target=run, name="ensure-bucket", daemon=True)
        thread.start()
        return thread

    def upload(
        self, files: Sequence[ExportedFile], design_name: str, spec_sha256: str
    ) -> list[Artifact]:
        """Store every file with its meta.json, or leave nothing behind and raise."""
        written: list[str] = []
        artifacts: list[Artifact] = []
        try:
            self.ensure_bucket()
            for file in files:
                artifact_id = str(uuid.uuid4())
                prefix = f"artifacts/{artifact_id}"
                artifact = Artifact(
                    artifact_id=artifact_id,
                    kind=file.kind,
                    filename=file.filename,
                    object_key=f"{prefix}/{file.filename}",
                    sha256=hashlib.sha256(file.content).hexdigest(),
                    size_bytes=len(file.content),
                )
                content_type = CONTENT_TYPES[file.kind]
                meta = {
                    "artifact_id": artifact_id,
                    "kind": file.kind,
                    "filename": file.filename,
                    "sha256": artifact.sha256,
                    "size_bytes": artifact.size_bytes,
                    "content_type": content_type,
                    "design_name": design_name,
                    "spec_sha256": spec_sha256,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                for key, body, body_type in (
                    (artifact.object_key, file.content, content_type),
                    (f"{prefix}/meta.json", json.dumps(meta, indent=2).encode(), "application/json"),
                ):
                    # Before the put: one that times out may still have been stored.
                    written.append(key)
                    self._client.put_object(
                        Bucket=self._bucket, Key=key, Body=body, ContentType=body_type
                    )
                artifacts.append(artifact)
        except Exception as exc:
            leftovers = self._remove(written)
            detail = f"; could not remove {', '.join(leftovers)}" if leftovers else ""
            raise StorageError(f"artifact upload failed: {exc}{detail}") from exc
        return artifacts

    def remove_artifacts(self, artifacts: Sequence[Artifact]) -> list[str]:
        """Best-effort delete of the files and meta.json of artifacts this process just wrote.

        Returns the keys that could not be removed."""
        keys = [k for a in artifacts for k in (a.object_key, f"artifacts/{a.artifact_id}/meta.json")]
        return self._remove(keys)

    def _remove(self, keys: Sequence[str]) -> list[str]:
        failed = []
        for key in keys:
            try:
                self._client.delete_object(Bucket=self._bucket, Key=key)
            except Exception:
                logger.warning("could not remove %s after a failed upload", key)
                failed.append(key)
        return failed
