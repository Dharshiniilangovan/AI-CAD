from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.enums import DocKind
from app.services import markdown_service as svc
from app.services.errors import Conflict, NotFound


def test_first_version_is_1_and_active(session: Session) -> None:
    doc = svc.create_doc(session, "d1", DocKind.other)
    assert doc.active_version is None
    v1 = svc.add_version(session, doc, "hello\n")
    assert v1.version == 1
    assert doc.active_version == 1
    assert v1.content_hash == svc.hash_content("hello\n")
    assert len(v1.content_hash) == 64


def test_duplicate_content_with_latest_is_409(session: Session) -> None:
    doc = svc.create_doc(session, "d1", content="same")
    with pytest.raises(Conflict, match="identical to the latest version"):
        svc.add_version(session, doc, "same")
    assert [v.version for v in svc.list_versions(session, doc)] == [1]


def test_duplicate_doc_name_is_409(session: Session) -> None:
    svc.create_doc(session, "d1")
    with pytest.raises(Conflict, match="already exists"):
        svc.create_doc(session, "d1")


def test_diff_is_unified_text(session: Session) -> None:
    doc = svc.create_doc(session, "prompt", content="line one\nline two\n")
    svc.add_version(session, doc, "line one\nline 2\nline three\n")
    out = svc.diff(session, doc, 1, 2)
    assert out.startswith("--- prompt@v1\n+++ prompt@v2\n")
    assert "-line two" in out
    assert "+line 2" in out
    assert "+line three" in out
    assert svc.diff(session, doc, 1, 1) == ""


def test_diff_unknown_version_404(session: Session) -> None:
    doc = svc.create_doc(session, "d", content="a")
    with pytest.raises(NotFound, match="Version 9"):
        svc.diff(session, doc, 1, 9)


def test_rollback_moves_pointer_only(session: Session) -> None:
    doc = svc.create_doc(session, "d", content="a")
    svc.add_version(session, doc, "b")
    svc.add_version(session, doc, "c")
    assert doc.active_version == 3
    svc.rollback(session, doc, 1)
    assert doc.active_version == 1
    # history intact
    assert [v.version for v in svc.list_versions(session, doc)] == [1, 2, 3]
    # next version continues after the highest, and becomes active
    v4 = svc.add_version(session, doc, "d")
    assert v4.version == 4 and doc.active_version == 4


def test_rollback_only_to_older_existing_versions(session: Session) -> None:
    doc = svc.create_doc(session, "d", content="a")
    svc.add_version(session, doc, "b")
    with pytest.raises(Conflict, match="older"):
        svc.rollback(session, doc, 2)
    with pytest.raises(NotFound):
        svc.rollback(session, doc, 7)


def test_markdown_http_flow(client: TestClient) -> None:
    r = client.post("/api/v1/context/docs", json={"name": "http-doc", "kind": "orchestration"})
    assert r.status_code == 201
    doc_id = r.json()["id"]
    assert r.json()["active_version"] is None

    r = client.post(f"/api/v1/context/docs/{doc_id}/versions", json={"content": "a\nb\n"})
    assert r.status_code == 201 and r.json()["version"] == 1
    r = client.post(f"/api/v1/context/docs/{doc_id}/versions", json={"content": "a\nb\n"})
    assert r.status_code == 409
    r = client.post(f"/api/v1/context/docs/{doc_id}/versions", json={"content": "a\nc\n"})
    assert r.status_code == 201

    r = client.get(f"/api/v1/context/docs/{doc_id}/diff", params={"from": 1, "to": 2})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "-b" in r.text and "+c" in r.text

    r = client.post(f"/api/v1/context/docs/{doc_id}/rollback", json={"to_version": 1})
    assert r.status_code == 200 and r.json()["active_version"] == 1
    assert client.get(f"/api/v1/context/docs/{doc_id}").json()["active_version"] == 1
    assert len(client.get(f"/api/v1/context/docs/{doc_id}/versions").json()) == 2
    assert client.get(f"/api/v1/context/docs/{doc_id}/versions/2").json()["content"] == "a\nc\n"

    assert client.get("/api/v1/context/docs/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/api/v1/context/docs/not-a-uuid").status_code == 422
    assert any(d["name"] == "http-doc" for d in client.get("/api/v1/context/docs").json())
