from __future__ import annotations

import difflib
import hashlib
import uuid

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.audit import events as ev
from app.audit.actor import SYSTEM, Actor
from app.models.enums import DocKind
from app.models.markdown import MarkdownDoc, MarkdownVersion
from app.services import audit_service
from app.services.errors import Conflict, NotFound


def hash_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def get_doc(session: Session, doc_id: uuid.UUID, *, lock: bool = False) -> MarkdownDoc:
    doc = session.get(MarkdownDoc, doc_id, with_for_update=lock)
    if doc is None:
        raise NotFound(f"Markdown doc {doc_id} not found")
    return doc


def get_doc_by_name(session: Session, name: str) -> MarkdownDoc | None:
    return session.scalar(select(MarkdownDoc).where(MarkdownDoc.name == name))


def list_docs(session: Session) -> list[MarkdownDoc]:
    return list(session.scalars(select(MarkdownDoc).order_by(MarkdownDoc.name)))


def create_doc(
    session: Session,
    name: str,
    kind: DocKind = DocKind.other,
    content: str | None = None,
    message: str = "",
    author: str = "user",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> MarkdownDoc:
    if get_doc_by_name(session, name) is not None:
        raise Conflict(f"A markdown doc named '{name}' already exists")
    doc = MarkdownDoc(name=name, kind=kind, active_version=None)
    session.add(doc)
    session.flush()
    audit_service.record(
        session,
        ev.MARKDOWN_DOC_CREATED,
        actor,
        run_id=run_id,
        subject_type="markdown_doc",
        subject_id=str(doc.id),
        inputs={"name": name, "kind": kind.value},
        output={"id": str(doc.id), "active_version": None},
    )
    if content is not None:
        add_version(session, doc, content, message, author, actor=actor, run_id=run_id)
    return doc


def latest_version(session: Session, doc: MarkdownDoc) -> MarkdownVersion | None:
    return session.scalars(
        select(MarkdownVersion)
        .where(MarkdownVersion.doc_id == doc.id)
        .order_by(desc(MarkdownVersion.version))
        .limit(1)
    ).first()


def add_version(
    session: Session,
    doc: MarkdownDoc,
    content: str,
    message: str = "",
    author: str = "user",
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> MarkdownVersion:
    """Append a version and make it active. 409 if identical to the latest version."""
    get_doc(session, doc.id, lock=True)  # serialise concurrent writers on this doc
    latest = latest_version(session, doc)
    digest = hash_content(content)
    if latest is not None and latest.content_hash == digest:
        raise Conflict(
            f"Content is identical to the latest version (v{latest.version}) of "
            f"'{doc.name}'; nothing to add"
        )
    version = MarkdownVersion(
        doc_id=doc.id,
        version=(latest.version if latest else 0) + 1,
        content=content,
        content_hash=digest,
        message=message,
        author=author,
    )
    session.add(version)
    doc.active_version = version.version
    session.flush()
    audit_service.record(
        session,
        ev.MARKDOWN_VERSION_ADDED,
        actor,
        run_id=run_id,
        subject_type="markdown_doc",
        subject_id=str(doc.id),
        inputs={
            "doc": doc.name,
            "content_hash": digest,
            "content_length": len(content),
            "message": message,
            "author": author,
        },
        output={"version": version.version, "active_version": doc.active_version},
    )
    return version


def list_versions(session: Session, doc: MarkdownDoc) -> list[MarkdownVersion]:
    return list(
        session.scalars(
            select(MarkdownVersion)
            .where(MarkdownVersion.doc_id == doc.id)
            .order_by(MarkdownVersion.version)
        )
    )


def get_version(session: Session, doc: MarkdownDoc, version: int) -> MarkdownVersion:
    found = session.scalar(
        select(MarkdownVersion).where(
            MarkdownVersion.doc_id == doc.id, MarkdownVersion.version == version
        )
    )
    if found is None:
        raise NotFound(f"Version {version} of markdown doc '{doc.name}' not found")
    return found


def diff(session: Session, doc: MarkdownDoc, from_version: int, to_version: int) -> str:
    """Unified diff between two versions ('' if identical)."""
    a = get_version(session, doc, from_version)
    b = get_version(session, doc, to_version)
    lines = difflib.unified_diff(
        a.content.splitlines(),
        b.content.splitlines(),
        fromfile=f"{doc.name}@v{a.version}",
        tofile=f"{doc.name}@v{b.version}",
        lineterm="",
    )
    out = "\n".join(lines)
    return out + "\n" if out else ""


def rollback(
    session: Session,
    doc: MarkdownDoc,
    to_version: int,
    *,
    actor: Actor = SYSTEM,
    run_id: uuid.UUID | None = None,
) -> MarkdownDoc:
    """Move active_version back to an existing older version. History is never deleted."""
    get_doc(session, doc.id, lock=True)
    target = get_version(session, doc, to_version)
    if doc.active_version is None:
        raise Conflict(f"Markdown doc '{doc.name}' has no versions to roll back")
    if target.version >= doc.active_version:
        raise Conflict(
            f"Can only roll back to a version older than the active one "
            f"(active is v{doc.active_version}, requested v{to_version})"
        )
    from_version = doc.active_version
    doc.active_version = target.version
    session.flush()
    audit_service.record(
        session,
        ev.MARKDOWN_ROLLBACK,
        actor,
        run_id=run_id,
        subject_type="markdown_doc",
        subject_id=str(doc.id),
        inputs={"doc": doc.name, "from_version": from_version, "to_version": to_version},
        output={"active_version": doc.active_version},
    )
    return doc
