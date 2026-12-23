from __future__ import annotations

from fastapi import APIRouter

from app.rules import current_rules
from app.schemas.validation import RulesOut

router = APIRouter(prefix="/rules", tags=["rules"])


@router.get("", response_model=RulesOut)
def get_rules():
    """The design rules in force now, and the sha256 of the file they came from."""
    loaded = current_rules()
    return {"rules": loaded.rules, "sha256": loaded.sha256, "path": loaded.path}
