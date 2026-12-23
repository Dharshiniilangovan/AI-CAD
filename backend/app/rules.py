from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.config import get_settings


class RulesError(Exception):
    """Raised when the rules file is missing, unreadable or invalid."""


class Range(BaseModel):
    # strict: "1.0" or true is a mistake in the file, not a number.
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    min: float = Field(gt=0)
    max: float = Field(gt=0)

    @model_validator(mode="after")
    def _min_le_max(self) -> "Range":
        if self.min > self.max:
            raise ValueError(f"min ({self.min}) must be <= max ({self.max})")
        return self


class PercentRange(Range):
    min: float = Field(ge=0, le=100)
    max: float = Field(gt=0, le=100)


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    wall_thickness_min_mm: float = Field(gt=0)
    draft_angle_min_deg: float = Field(ge=0, lt=90)
    handle_diameter_mm: Range
    handle_length_mm: Range
    coupling_clearance_mm: Range
    cavity_margin_min_percent: float = Field(ge=0, le=100)
    # On hold, decided later: the key may be absent or null. No other key may be.
    regression_deviation_threshold_percent: Optional[float] = Field(default=None, ge=0)
    roundtrip_volume_error_max_percent: float = Field(ge=0, le=100)
    oring_squeeze_percent: PercentRange
    oring_groove_fill_max_percent: float = Field(gt=0, le=100)
    planner_gap_similarity_threshold: float = Field(gt=0, le=1)
    agent_factory_require_signoff: bool
    agent_factory_duplicate_similarity: float = Field(gt=0, le=1)
    agent_factory_judge_min_similarity: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _judge_band(self) -> "Rules":
        if self.agent_factory_judge_min_similarity > self.agent_factory_duplicate_similarity:
            raise ValueError(
                "agent_factory_judge_min_similarity must not exceed agent_factory_duplicate_similarity"
            )
        return self


@dataclass(frozen=True)
class LoadedRules:
    """The rules together with the sha256 of the exact file content they came from."""

    rules: Rules
    sha256: str
    path: str


def _format_validation_error(path: Path, exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        lines.append(f"  - {loc}: {err['msg']}")
    return f"Invalid rules in {path}:\n" + "\n".join(lines)


def _parse(path: Path, content: bytes) -> Rules:
    try:
        data = yaml.safe_load(content.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise RulesError(f"Rules file {path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise RulesError(f"Rules file {path} must contain a YAML mapping at the top level")
    try:
        return Rules.model_validate(data)
    except ValidationError as exc:
        raise RulesError(_format_validation_error(path, exc)) from exc


def load_rules(path: str | Path) -> Rules:
    """Load and validate a rules YAML file. Raises RulesError with a clear message."""
    p = Path(path)
    if not p.is_file():
        raise RulesError(f"Rules file not found: {p}")
    return _parse(p, p.read_bytes())


# path -> ((mtime_ns, size), rules). Only files that loaded successfully are remembered.
_cache: dict[str, tuple[tuple[int, int], LoadedRules]] = {}


def current_rules(path: str | Path | None = None) -> LoadedRules:
    """The rules in force now: re-read whenever the file's mtime or size changes.

    A broken edit raises RulesError; the previous rules are never used in its place."""
    p = Path(path) if path is not None else Path(get_settings().rules_path)
    try:
        with p.open("rb") as f:
            # Stamp and content come from the same open file, so they always belong together.
            stat = os.fstat(f.fileno())
            stamp = (stat.st_mtime_ns, stat.st_size)
            cached = _cache.get(str(p))
            if cached is not None and cached[0] == stamp:
                return cached[1]
            content = f.read()
    except FileNotFoundError:
        raise RulesError(f"Rules file not found: {p}") from None
    except OSError as exc:
        raise RulesError(f"Rules file {p} cannot be read: {exc}") from exc
    loaded = LoadedRules(_parse(p, content), hashlib.sha256(content).hexdigest(), str(p))
    _cache[str(p)] = (stamp, loaded)
    return loaded
