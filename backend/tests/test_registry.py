from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.enums import ItemKind, ItemStatus
from app.services import registry_service as svc
from app.services.errors import Conflict, Invalid, NotFound

SKILL = {"instructions_md": "# a"}
MCP = {"transport": "streamable-http", "url": "http://x/mcp", "declared_tools": ["t"]}


def test_versions_auto_increment(session: Session) -> None:
    item = svc.create_item(session, ItemKind.skill, "s")
    assert svc.add_version(session, item, SKILL).version == 1
    assert svc.add_version(session, item, SKILL).version == 2


def test_item_name_unique_per_kind(session: Session) -> None:
    svc.create_item(session, ItemKind.skill, "same")
    svc.create_item(session, ItemKind.tool, "same")  # other kind: fine
    with pytest.raises(Conflict, match="already exists"):
        svc.create_item(session, ItemKind.skill, "same")


def test_published_version_is_immutable(session: Session) -> None:
    item = svc.create_item(session, ItemKind.skill, "s")
    svc.add_version(session, item, SKILL)
    svc.patch_version(session, item, 1, spec={"instructions_md": "# edited while draft"})
    svc.publish(session, item, 1)
    with pytest.raises(Conflict, match="immutable"):
        svc.patch_version(session, item, 1, spec={"instructions_md": "# nope"})
    with pytest.raises(Conflict, match="immutable"):
        svc.patch_version(session, item, 1, changelog="nope")
    assert svc.get_version(session, item, 1).spec == {"instructions_md": "# edited while draft"}
    with pytest.raises(Conflict, match="not draft"):
        svc.publish(session, item, 1)


def test_deprecate_rules(session: Session) -> None:
    item = svc.create_item(session, ItemKind.skill, "s")
    svc.add_version(session, item, SKILL)
    with pytest.raises(Conflict, match="only published"):
        svc.deprecate(session, item, 1)
    svc.publish(session, item, 1)
    ver = svc.deprecate(session, item, 1)
    assert ver.status == ItemStatus.deprecated and ver.deprecated_at is not None
    with pytest.raises(Conflict):
        svc.patch_version(session, item, 1, changelog="x")


@pytest.mark.parametrize(
    "kind,spec,fragment",
    [
        (ItemKind.skill, {}, "instructions_md"),
        (ItemKind.skill, {"instructions_md": "x", "extra": 1}, "extra"),
        (ItemKind.tool, {"kind": "soap", "input_schema": {}, "description": "d"}, "kind"),
        (ItemKind.mcp_server, {"transport": "streamable-http", "declared_tools": []}, "url"),
        (ItemKind.mcp_server, {"transport": "stdio"}, "command"),
    ],
)
def test_spec_validation_per_kind(
    session: Session, kind: ItemKind, spec: dict, fragment: str
) -> None:
    item = svc.create_item(session, kind, "n")
    with pytest.raises(Invalid, match=fragment):
        svc.add_version(session, item, spec)


def test_find_published_version_only_matches_published(session: Session) -> None:
    item = svc.create_item(session, ItemKind.mcp_server, "m")
    svc.add_version(session, item, MCP)
    assert svc.find_published_version(session, ItemKind.mcp_server, "m", 1) is None
    svc.publish(session, item, 1)
    assert svc.find_published_version(session, ItemKind.mcp_server, "m", 1) is not None
    svc.deprecate(session, item, 1)
    assert svc.find_published_version(session, ItemKind.mcp_server, "m", 1) is None


def test_registry_http_flow(client: TestClient) -> None:
    r = client.post("/api/v1/registry/items", json={"kind": "skill", "name": "http-skill"})
    assert r.status_code == 201
    iid = r.json()["id"]
    assert client.post("/api/v1/registry/items", json={"kind": "skill", "name": "http-skill"}).status_code == 409

    r = client.post(f"/api/v1/registry/items/{iid}/versions", json={"spec": {"bad": 1}})
    assert r.status_code == 422 and "instructions_md" in r.json()["detail"]
    r = client.post(f"/api/v1/registry/items/{iid}/versions", json={"spec": SKILL, "changelog": "first"})
    assert r.status_code == 201 and r.json()["status"] == "draft"

    r = client.patch(f"/api/v1/registry/items/{iid}/versions/1", json={"changelog": "edited"})
    assert r.status_code == 200 and r.json()["changelog"] == "edited"
    assert client.patch(f"/api/v1/registry/items/{iid}/versions/1", json={}).status_code == 422

    r = client.post(f"/api/v1/registry/items/{iid}/versions/1/publish")
    assert r.status_code == 200 and r.json()["status"] == "published" and r.json()["published_at"]
    r = client.patch(f"/api/v1/registry/items/{iid}/versions/1", json={"changelog": "again"})
    assert r.status_code == 409 and "immutable" in r.json()["detail"]
    assert client.post(f"/api/v1/registry/items/{iid}/versions/1/publish").status_code == 409
    assert client.post(f"/api/v1/registry/items/{iid}/versions/9/publish").status_code == 404

    r = client.post(f"/api/v1/registry/items/{iid}/versions/1/deprecate")
    assert r.status_code == 200 and r.json()["status"] == "deprecated"

    assert [i["name"] for i in client.get("/api/v1/registry/items", params={"kind": "skill"}).json()] == ["http-skill"]
    assert client.get("/api/v1/registry/items", params={"kind": "tool"}).json() == []
    assert client.get(f"/api/v1/registry/items/{iid}").json()["name"] == "http-skill"
    assert len(client.get(f"/api/v1/registry/items/{iid}/versions").json()) == 1
    assert client.get("/api/v1/registry/items/00000000-0000-0000-0000-000000000000").status_code == 404
