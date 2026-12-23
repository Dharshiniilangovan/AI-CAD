from __future__ import annotations

import uuid
from typing import Any

from pydantic import ValidationError
from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.audit import events as ev
from app.audit.actor import SYSTEM, Actor
from app.models.base import utcnow
from app.models.enums import ItemKind, ItemStatus
from app.models.registry import RegistryItem, RegistryItemVersion
from app.schemas.registry import SPEC_MODELS
from app.services import audit_service
from app.services.errors import Conflict, Invalid, NotFound


def validate_spec(kind: ItemKind, spec: dict[str, Any]) -> dict[str, Any]:
    try:
        return SPEC_MODELS[kind].model_validate(spec).model_dump(mode="json")
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'spec'}: {e['msg']}" for e in exc.errors()
        )
        raise Invalid(f"Invalid {kind.value} spec: {problems}") from exc


def get_item(session: Session, item_id: uuid.UUID, *, lock: bool = False) -> RegistryItem:
    item = session.get(RegistryItem, item_id, with_for_update=lock)
    if item is None:
        raise NotFound(f"Registry item {item_id} not found")
    return item


def list_items(session: Session, kind: ItemKind | None = None) -> list[RegistryItem]:
    q = select(RegistryItem).order_by(RegistryItem.kind, RegistryItem.name)
    if kind is not None:
        q = q.where(RegistryItem.kind == kind)
    return list(session.scalars(q))


def find_item(session: Session, kind: ItemKind, name: str) -> RegistryItem | None:
    return session.scalar(
        select(RegistryItem).where(RegistryItem.kind == kind, RegistryItem.name == name)
    )


def create_item(
    session: Session,
    kind: ItemKind,
    name: str,
    description: str = "",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> RegistryItem:
    if find_item(session, kind, name) is not None:
        raise Conflict(f"A {kind.value} named '{name}' already exists")
    item = RegistryItem(kind=kind, name=name, description=description)
    session.add(item)
    session.flush()
    audit_service.record(
        session,
        ev.REGISTRY_ITEM_CREATED,
        actor,
        run_id=run_id,
        subject_type="registry_item",
        subject_id=str(item.id),
        inputs={"kind": kind.value, "name": name, "description": description},
        output={"id": str(item.id)},
    )
    return item


def add_version(
    session: Session,
    item: RegistryItem,
    spec: dict[str, Any],
    changelog: str = "",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> RegistryItemVersion:
    clean = validate_spec(item.kind, spec)
    get_item(session, item.id, lock=True)
    latest = session.scalar(
        select(RegistryItemVersion.version)
        .where(RegistryItemVersion.item_id == item.id)
        .order_by(desc(RegistryItemVersion.version))
        .limit(1)
    )
    ver = RegistryItemVersion(
        item_id=item.id,
        version=(latest or 0) + 1,
        spec=clean,
        changelog=changelog,
        status=ItemStatus.draft,
    )
    session.add(ver)
    session.flush()
    audit_service.record(
        session,
        ev.REGISTRY_VERSION_CREATED,
        actor,
        run_id=run_id,
        subject_type="registry_item_version",
        subject_id=str(ver.id),
        inputs={"item": item.name, "kind": item.kind.value, "spec": clean, "changelog": changelog},
        output={"version": ver.version, "status": ver.status.value},
    )
    return ver


def list_versions(session: Session, item: RegistryItem) -> list[RegistryItemVersion]:
    return list(
        session.scalars(
            select(RegistryItemVersion)
            .where(RegistryItemVersion.item_id == item.id)
            .order_by(RegistryItemVersion.version)
        )
    )


def get_version(session: Session, item: RegistryItem, version: int) -> RegistryItemVersion:
    found = session.scalar(
        select(RegistryItemVersion).where(
            RegistryItemVersion.item_id == item.id, RegistryItemVersion.version == version
        )
    )
    if found is None:
        raise NotFound(f"Version {version} of {item.kind.value} '{item.name}' not found")
    return found


def _label(item: RegistryItem, ver: RegistryItemVersion) -> str:
    return f"{item.kind.value} '{item.name}' v{ver.version}"


def patch_version(
    session: Session,
    item: RegistryItem,
    version: int,
    spec: dict[str, Any] | None = None,
    changelog: str | None = None,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> RegistryItemVersion:
    ver = get_version(session, item, version)
    if ver.status != ItemStatus.draft:
        raise Conflict(
            f"{_label(item, ver).capitalize()} is {ver.status.value} and immutable; "
            f"only draft versions can be edited. Add a new version instead"
        )
    if spec is not None:
        ver.spec = validate_spec(item.kind, spec)
    if changelog is not None:
        ver.changelog = changelog
    session.flush()
    changed: dict[str, Any] = {}
    if spec is not None:
        changed["spec"] = ver.spec
    if changelog is not None:
        changed["changelog"] = changelog
    audit_service.record(
        session,
        ev.REGISTRY_VERSION_PATCHED,
        actor,
        run_id=run_id,
        subject_type="registry_item_version",
        subject_id=str(ver.id),
        inputs={"item": item.name, "kind": item.kind.value, "version": ver.version, **changed},
        output={"version": ver.version, "status": ver.status.value},
    )
    return ver


def publish(
    session: Session,
    item: RegistryItem,
    version: int,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> RegistryItemVersion:
    ver = get_version(session, item, version)
    if ver.status != ItemStatus.draft:
        raise Conflict(
            f"Cannot publish {_label(item, ver)}: it is {ver.status.value}, not draft"
        )
    ver.status = ItemStatus.published
    ver.published_at = utcnow()
    session.flush()
    audit_service.record(
        session,
        ev.REGISTRY_VERSION_PUBLISHED,
        actor,
        run_id=run_id,
        subject_type="registry_item_version",
        subject_id=str(ver.id),
        inputs={
            "item": item.name,
            "kind": item.kind.value,
            "version": ver.version,
            "from_status": ItemStatus.draft.value,
            "to_status": ItemStatus.published.value,
        },
        output={"version": ver.version, "status": ver.status.value},
    )
    return ver


def deprecate(
    session: Session,
    item: RegistryItem,
    version: int,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> RegistryItemVersion:
    ver = get_version(session, item, version)
    if ver.status != ItemStatus.published:
        raise Conflict(
            f"Cannot deprecate {_label(item, ver)}: it is {ver.status.value}; "
            f"only published versions can be deprecated"
        )
    ver.status = ItemStatus.deprecated
    ver.deprecated_at = utcnow()
    session.flush()
    audit_service.record(
        session,
        ev.REGISTRY_VERSION_DEPRECATED,
        actor,
        run_id=run_id,
        subject_type="registry_item_version",
        subject_id=str(ver.id),
        inputs={
            "item": item.name,
            "kind": item.kind.value,
            "version": ver.version,
            "from_status": ItemStatus.published.value,
            "to_status": ItemStatus.deprecated.value,
        },
        output={"version": ver.version, "status": ver.status.value},
    )
    return ver


def find_published_version(
    session: Session, kind: ItemKind, name: str, version: int
) -> RegistryItemVersion | None:
    return session.scalar(
        select(RegistryItemVersion)
        .join(RegistryItem, RegistryItem.id == RegistryItemVersion.item_id)
        .where(
            RegistryItem.kind == kind,
            RegistryItem.name == name,
            RegistryItemVersion.version == version,
            RegistryItemVersion.status == ItemStatus.published,
        )
    )
