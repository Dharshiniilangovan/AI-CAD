from __future__ import annotations

from functools import lru_cache

from neo4j import Driver, GraphDatabase

from app.config import get_settings


@lru_cache
def get_driver() -> Driver:
    """Neo4j driver, created on first use. Creating it does not connect."""
    s = get_settings()
    return GraphDatabase.driver(
        s.neo4j_uri,
        auth=(s.neo4j_user, s.neo4j_password),
        connection_timeout=3,
        connection_acquisition_timeout=3,
        max_transaction_retry_time=3,
    )


def verify_connectivity(driver: Driver | None = None) -> None:
    """Raise if Neo4j is unreachable or rejects the credentials."""
    (driver or get_driver()).verify_connectivity()
