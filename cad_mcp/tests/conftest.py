from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError

from cad_mcp.backend_client import BackendClient

from cad_mcp.geometry.assembly import ToothbrushModel, build_model
from cad_mcp.metrics import Metrics, measure
from cad_mcp.spec import DesignSpec
from cad_mcp.storage import ArtifactStore


class FakeS3:
    """In-memory S3 with the three calls the store uses."""

    def __init__(self, fail_on_put: int | None = None) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.buckets: set[str] = set()
        self.puts = 0
        self.fail_on_put = fail_on_put

    def create_bucket(self, Bucket: str) -> None:
        if Bucket in self.buckets:
            raise ClientError({"Error": {"Code": "BucketAlreadyOwnedByYou"}}, "CreateBucket")
        self.buckets.add(Bucket)

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:
        self.puts += 1
        if self.puts == self.fail_on_put:
            raise ConnectionError("minio went away")
        self.objects[Key] = {"Bucket": Bucket, "Body": Body, "ContentType": ContentType}

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.objects.pop(Key, None)


class FakeBackend:
    """The backend's ingest endpoint, behind an httpx MockTransport.

    Queue `responses` (an httpx.Response, an exception to raise, or a callable taking the
    request) to script failures; once the queue is empty it answers like a healthy backend."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.responses: list[Any] = []
        self.sleeps: list[float] = []
        self.designs: dict[str, int] = {}  # design id -> versions so far

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    @property
    def client(self) -> BackendClient:
        return BackendClient(
            "http://backend.test",
            transport=httpx.MockTransport(self._handle),
            sleep=self.sleeps.append,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.responses:
            scripted = self.responses.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted(request) if callable(scripted) else scripted
        body = json.loads(request.content)
        design_id = body["design_id"] or str(uuid.uuid4())
        version = self.designs.get(design_id, 0) + 1
        self.designs[design_id] = version
        return httpx.Response(
            201,
            json={"design_id": design_id, "version": version, "created": True, "artifacts": []},
        )


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def s3() -> FakeS3:
    return FakeS3()


@pytest.fixture
def store(s3: FakeS3) -> ArtifactStore:
    return ArtifactStore(s3, "cad-artifacts")


@pytest.fixture(scope="session")
def default_model() -> ToothbrushModel:
    return build_model(DesignSpec())


@pytest.fixture(scope="session")
def default_metrics(default_model: ToothbrushModel) -> Metrics:
    return measure(default_model)


def measured(**sections: Any) -> Metrics:
    return measure(build_model(DesignSpec(**sections)))
