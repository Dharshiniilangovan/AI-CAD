"""Names used in the knowledge graph, and the constraints/indexes that back them.

Neo4j Community: single-property UNIQUE constraints only (no node keys), no APOC."""
from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

# Labels and relationship types are fixed constants. Cypher text is built from these only;
# every value that comes from data travels as a query parameter.
DESIGN = "Design"
FEATURE = "Feature"
PARAMETER = "Parameter"
ARTIFACT = "Artifact"
AGENT_RUN = "AgentRun"
VALIDATION_RESULT = "ValidationResult"

NODE_LABELS = (DESIGN, FEATURE, PARAMETER, ARTIFACT, AGENT_RUN, VALIDATION_RESULT)

HAS_FEATURE = "HAS_FEATURE"
MATES_WITH = "MATES_WITH"
DERIVED_FROM = "DERIVED_FROM"
VALIDATED_BY = "VALIDATED_BY"
PRODUCED_BY = "PRODUCED_BY"
HAS_PARAMETER = "HAS_PARAMETER"
HAS_ARTIFACT = "HAS_ARTIFACT"

REL_TYPES = (
    HAS_FEATURE,
    MATES_WITH,
    DERIVED_FROM,
    VALIDATED_BY,
    PRODUCED_BY,
    HAS_PARAMETER,
    HAS_ARTIFACT,
)

# The property that uniquely identifies a node of each label.
UNIQUE_PROPERTY = {
    DESIGN: "key",
    FEATURE: "key",
    PARAMETER: "key",
    ARTIFACT: "artifact_id",
    AGENT_RUN: "event_id",
    VALIDATION_RESULT: "key",
}

CONSTRAINT_NAMES = {
    DESIGN: "design_key_unique",
    FEATURE: "feature_key_unique",
    PARAMETER: "parameter_key_unique",
    ARTIFACT: "artifact_id_unique",
    AGENT_RUN: "agent_run_event_id_unique",
    VALIDATION_RESULT: "validation_result_key_unique",
}

CONSTRAINTS = tuple(
    f"CREATE CONSTRAINT {CONSTRAINT_NAMES[label]} IF NOT EXISTS "
    f"FOR (n:{label}) REQUIRE n.{UNIQUE_PROPERTY[label]} IS UNIQUE"
    for label in NODE_LABELS
)

# Every node carries design_id: look a design's nodes up (and delete them) by it.
INDEX_NAMES = {label: f"{label.lower()}_design_id_index" for label in NODE_LABELS}
INDEXES = tuple(
    f"CREATE INDEX {INDEX_NAMES[label]} IF NOT EXISTS FOR (n:{label}) ON (n.design_id)"
    for label in NODE_LABELS
)


def ensure_schema(driver: Any) -> None:
    """Create the constraints and indexes (idempotent). Raises if Neo4j is unreachable."""
    with driver.session() as session:
        for statement in (*CONSTRAINTS, *INDEXES):
            session.run(statement).consume()


_lock = threading.Lock()
_ready_for: Any = None


def ensure_schema_once(driver: Any) -> None:
    """ensure_schema, but only until it has succeeded for this driver."""
    global _ready_for
    if _ready_for is driver:
        return
    with _lock:
        if _ready_for is driver:
            return
        ensure_schema(driver)
        _ready_for = driver


def forget_schema_state() -> None:
    """For tests: make the next ensure_schema_once do its work again."""
    global _ready_for
    _ready_for = None
