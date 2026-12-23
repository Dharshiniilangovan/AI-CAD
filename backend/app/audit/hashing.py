"""Canonical JSON + hash chain primitives.

Everything that is hashed is first *normalised* so that the value we hash is exactly the
value Postgres hands back (JSONB is numeric, not float; text cannot hold NUL):

* NaN / +-Infinity            -> the strings "NaN" / "Infinity" / "-Infinity"
* -0.0                         -> 0.0
* integral floats >= 1e16      -> int (Postgres prints them without an exponent, so they
                                  come back as integers)
* NUL characters in strings    -> the literal text "\\u0000"
* unpaired surrogates          -> "?" (not valid UTF-8)
* UUID / datetime / Enum / other objects -> str / ISO string / value
Normalisation is idempotent.
"""
from __future__ import annotations

import enum
import hashlib
import json
import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

GENESIS_HASH = "0" * 64


def clean_text(value: str) -> str:
    return value.replace("\x00", "\\u0000").encode("utf-8", "replace").decode("utf-8")


def normalize(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, enum.Enum):
        return normalize(value.value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value == 0.0:
            return 0.0  # also maps -0.0
        if value.is_integer() and abs(value) >= 1e16:
            return int(Decimal(repr(value)))
        return value
    if isinstance(value, str):
        return clean_text(str(value))
    if isinstance(value, dict):
        return {clean_text(str(k)): normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [normalize(v) for v in value]
    if isinstance(value, datetime):
        return format_ts(value)
    if isinstance(value, (uuid.UUID, Decimal, bytes)):
        return clean_text(str(value))
    return clean_text(str(value))


def format_ts(ts: datetime) -> str:
    """UTC ISO-8601 with microseconds (timestamptz precision)."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical_json(obj: Any) -> str:
    return json.dumps(
        normalize(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def _opt(value: Any) -> str | None:
    return None if value is None else str(value)


def _opt_text(value: Any) -> str | None:
    return None if value is None else clean_text(str(value))


def event_payload(
    *,
    id: uuid.UUID,
    ts: datetime,
    run_id: uuid.UUID | None,
    parent_event_id: uuid.UUID | None,
    actor_type: Any,
    actor_name: str,
    event_type: str,
    subject_type: str | None,
    subject_id: str | None,
    status: Any,
    inputs: Any,
    reasoning: str | None,
    output: Any,
    metadata: Any,
) -> dict[str, Any]:
    """The exact (seq-independent) field set that is hashed. Used when writing and verifying."""
    return {
        "id": str(id),
        "ts": format_ts(ts),
        "run_id": _opt(run_id),
        "parent_event_id": _opt(parent_event_id),
        "actor_type": str(getattr(actor_type, "value", actor_type)),
        "actor_name": clean_text(actor_name),
        "event_type": clean_text(event_type),
        "subject_type": _opt_text(subject_type),
        "subject_id": _opt_text(subject_id),
        "status": str(getattr(status, "value", status)),
        "inputs": normalize(inputs),
        "reasoning": _opt_text(reasoning),
        "output": normalize(output),
        "metadata": normalize(metadata),
    }


def compute_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + canonical_json(payload)).encode("utf-8")).hexdigest()
