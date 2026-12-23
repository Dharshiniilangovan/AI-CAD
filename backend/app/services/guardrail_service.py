"""Guardrails: refuse a proposed spec before any geometry is built.

Uses the gates' own rule definitions (app.validation.limits), so there is one source of truth for
every limit. This is a tool only: nothing calls it automatically."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from app.audit import events as ev
from app.models.enums import EventStatus
from app.rules import current_rules
from app.services import audit_service
from app.services.audit_service import Actor
from app.validation.limits import RULES, as_number, compare_text, dig

# Rules that can be judged on a spec alone, and the spec field (cad_mcp/spec.py) each one limits.
SPEC_PATHS = {
    "dfm.min_wall_thickness": "handle.wall_thickness_mm",
    "dfm.min_draft_angle": "handle.draft_angle_deg",
    "ergonomics.handle_diameter": "handle.grip_diameter_mm",
    "ergonomics.handle_length": "handle.length_mm",
    "assembly_fit.coupling_clearance": "head_coupling.socket_clearance_mm",
}


def check_spec(session: Session, spec: dict[str, Any], actor: Actor) -> dict[str, Any]:
    """{"ok", "violations"}; records one audit event. A limited field that is absent or is not a
    number is a violation with value None: what cannot be checked is not let through."""
    loaded = current_rules()
    violations: list[dict[str, Any]] = []
    checked: dict[str, float | None] = {}
    reasons: list[str] = []
    for rule, path in SPEC_PATHS.items():
        definition = RULES[rule]
        assert definition.limit is not None
        limit = definition.limit(loaded.rules)
        value = as_number(dig(spec, path))
        checked[path] = value
        if value is not None and limit.allows(value):
            continue
        violations.append(
            {
                "rule": rule,
                "spec_path": path,
                "value": value,
                "limit": limit.threshold,
                "severity": "block",
            }
        )
        why = (
            "is missing or not a number"
            if value is None
            else compare_text(value, limit, definition.unit)
        )
        reasons.append(f"{rule}: {path} {why}")

    ok = not violations
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    audit_service.record(
        session,
        ev.GUARDRAIL_SPEC_CHECKED,
        actor,
        subject_type="design_spec",
        subject_id=hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest(),
        status=EventStatus.ok if ok else EventStatus.blocked,
        inputs={"checked": checked, "rules_sha256": loaded.sha256},
        reasoning="; ".join(reasons) or "every limit that a spec can be checked against is met",
        output={"ok": ok, "violations": violations},
    )
    return {"ok": ok, "violations": violations}
