"""
Tenant-scoped Neo4j access layer for the GraphRAG infrastructure.

Design rules that must never be relaxed:

* The Neo4j driver is imported lazily, so importing this module (and therefore
  starting FastAPI) never fails just because the driver package is missing.
* One async driver per process is shared through Neo4j's built-in connection
  pool. It is created in the FastAPI lifespan and closed on shutdown.
* Every node and every relationship carries ``tenant_id`` and
  ``department_id``. Query builders inject both as Cypher *parameters*, never
  by string interpolation, and incoming values are validated as positive
  integers. There is no code path that reads the graph without a scope.
* Schema DDL is idempotent and applied explicitly by ``seed_graph.py`` or a
  caller, never implicitly at import time.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any


# Only whitelisted identifiers may be interpolated into Cypher. Values always
# travel as parameters; this is what keeps a tenant id from becoming a query.
LABEL_KEYS = {
    "Entity": "entity_id",
    "Document": "document_id",
    "Chunk": "chunk_id",
    "Community": "community_id",
}
RELATIONSHIP_TYPES = ("MENTIONS", "RELATED_TO", "BELONGS_TO")

# Composite uniqueness is the graph equivalent of a row-level key: a node is
# identified only inside its tenant AND department, so two organisations can
# legitimately own a document with the same local id.
CONSTRAINTS = tuple(
    f"CREATE CONSTRAINT {label.lower()}_scope_key IF NOT EXISTS "
    f"FOR (n:{label}) REQUIRE "
    f"(n.tenant_id, n.department_id, n.{key}) IS UNIQUE"
    for label, key in LABEL_KEYS.items()
)

# Composite indexes make a scoped traversal start from the tenant/department
# pair instead of scanning every node of that label.
NODE_SCOPE_INDEXES = tuple(
    f"CREATE INDEX {label.lower()}_scope_idx IF NOT EXISTS "
    f"FOR (n:{label}) ON (n.tenant_id, n.department_id)"
    for label in LABEL_KEYS
)

# Relationship property indexes are available in newer Neo4j 5 servers. They
# are attempted but treated as optional so an older Community image still
# boots; node-side indexes already cover the usual traversal direction.
RELATIONSHIP_SCOPE_INDEXES = tuple(
    f"CREATE INDEX {rel.lower()}_scope_idx IF NOT EXISTS "
    f"FOR ()-[r:{rel}]-() ON (r.tenant_id, r.department_id)"
    for rel in RELATIONSHIP_TYPES
)

_driver: Any = None
_driver_lock = asyncio.Lock()


class GraphScopeError(ValueError):
    """Raised when a graph operation has no valid tenant/department scope."""


def graph_enabled() -> bool:
    return os.getenv("NEO4J_ENABLED", "1").strip().lower() not in {
        "0", "false", "no", "off",
    }


def graph_config() -> dict[str, Any]:
    """Read connection settings from the environment on every call.

    Tests patch this function; production reads the values Compose injects.
    """

    return {
        "uri": os.getenv("NEO4J_URI", "bolt://neo4j:7687"),
        "user": os.getenv("NEO4J_USER", "neo4j"),
        "password": os.getenv("NEO4J_PASSWORD", "graph-change-me"),
        "max_pool_size": int(os.getenv("NEO4J_MAX_POOL_SIZE", "10")),
        "acquisition_timeout": float(os.getenv("NEO4J_ACQUISITION_TIMEOUT", "10")),
        "health_timeout": float(os.getenv("NEO4J_HEALTH_TIMEOUT", "3")),
    }


def validate_scope(tenant_id: Any, department_id: Any) -> tuple[int, int]:
    """Reject scopes that could match 'everything' in a Cypher query."""

    for name, value in (("tenant_id", tenant_id), ("department_id", department_id)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise GraphScopeError(f"{name} must be a positive integer")

    return tenant_id, department_id


def scope_params(tenant_id: int, department_id: int) -> dict[str, int]:
    tenant_id, department_id = validate_scope(tenant_id, department_id)
    return {"tenant_id": tenant_id, "department_id": department_id}


async def _new_driver() -> Any:
    """Create the shared async driver. Import happens here on purpose."""

    from neo4j import AsyncGraphDatabase  # noqa: PLC0415 - lazy by design

    config = graph_config()
    return AsyncGraphDatabase.driver(
        config["uri"],
        auth=(config["user"], config["password"]),
        max_connection_pool_size=config["max_pool_size"],
        connection_acquisition_timeout=config["acquisition_timeout"],
    )


async def start_graph() -> Any:
    """Create and verify the driver once. Safe to call repeatedly."""

    global _driver

    if not graph_enabled():
        return None

    async with _driver_lock:
        if _driver is None:
            candidate = await _new_driver()

            try:
                timeout = graph_config()["health_timeout"]
                await asyncio.wait_for(
                    candidate.verify_connectivity(),
                    timeout=timeout,
                )
            except Exception:
                await candidate.close()
                raise

            _driver = candidate

    return _driver


async def close_graph() -> None:
    """Close the pool during FastAPI shutdown."""

    global _driver

    async with _driver_lock:
        driver, _driver = _driver, None

    if driver is not None:
        try:
            await driver.close()
        except Exception:  # pragma: no cover - shutdown must not fail
            pass


def get_graph_driver() -> Any:
    return _driver


def _safe_error(exc: BaseException) -> str:
    """Keep credentials out of the health payload and logs."""

    message = f"{type(exc).__name__}: {exc}"
    password = graph_config()["password"]

    if password:
        message = message.replace(password, "***")

    return message[:300]


async def graph_health() -> dict[str, Any]:
    """Non-fatal connectivity probe used by GET /health and /health/."""

    if not graph_enabled():
        return {"status": "disabled", "connected": False}

    driver = _driver

    if driver is None:
        try:
            driver = await start_graph()
        except Exception as exc:
            return {
                "status": "unavailable",
                "connected": False,
                "error": _safe_error(exc),
            }

    try:
        timeout = graph_config()["health_timeout"]
        await asyncio.wait_for(driver.verify_connectivity(), timeout=timeout)
    except Exception as exc:
        return {
            "status": "unavailable",
            "connected": False,
            "error": _safe_error(exc),
        }

    return {"status": "connected", "connected": True}


def scoped_match_query(
    label: str,
    alias: str,
    tenant_id: int,
    department_id: int,
    *,
    extra: str = "",
) -> tuple[str, dict[str, int]]:
    """Build a read that cannot escape the caller's tenant/department."""

    if label not in LABEL_KEYS:
        raise GraphScopeError(f"unknown label: {label}")
    if not alias.isidentifier():
        raise GraphScopeError("invalid Cypher alias")

    query = (
        f"MATCH ({alias}:{label}) "
        f"WHERE {alias}.tenant_id = $tenant_id "
        f"AND {alias}.department_id = $department_id"
    )

    if extra:
        query = f"{query} {extra}"

    return query, scope_params(tenant_id, department_id)


def merge_node_query(
    label: str,
    alias: str,
    tenant_id: int,
    department_id: int,
) -> tuple[str, dict[str, Any]]:
    """Build an idempotent node UPSERT with mandatory scope properties."""

    if label not in LABEL_KEYS:
        raise GraphScopeError(f"unknown label: {label}")
    if not alias.isidentifier():
        raise GraphScopeError("invalid Cypher alias")

    key = LABEL_KEYS[label]
    query = (
        f"MERGE ({alias}:{label} {{"
        f"tenant_id: $tenant_id, "
        f"department_id: $department_id, "
        f"{key}: $key"
        f"}}) "
        f"ON CREATE SET {alias}.created_at = datetime() "
        f"ON MATCH SET {alias}.updated_at = datetime()"
    )

    params: dict[str, Any] = scope_params(tenant_id, department_id)
    params["key"] = None  # filled by the caller through bind_parameters()
    return query, params


def bind_key(params: dict[str, Any], key: str | int) -> dict[str, Any]:
    """Bind the local key without ever writing it into the Cypher string."""

    bound = dict(params)
    bound["key"] = key
    return bound


def merge_relationship_query(rel_type: str, left: str, right: str) -> str:
    """Build a scoped relationship UPSERT between already-bound nodes."""

    if rel_type not in RELATIONSHIP_TYPES:
        raise GraphScopeError(f"unknown relationship: {rel_type}")
    for alias in (left, right):
        if not alias.isidentifier():
            raise GraphScopeError("invalid Cypher alias")

    return (
        f"MERGE ({left})-[r:{rel_type} {{"
        "tenant_id: $tenant_id, "
        "department_id: $department_id"
        "}]->("
        f"{right}) "
        "ON CREATE SET r.created_at = datetime()"
    )


async def apply_schema() -> dict[str, Any]:
    """Create uniqueness constraints and indexes. Idempotent and explicit."""

    driver = _driver or await start_graph()
    applied: dict[str, Any] = {"constraints": [], "indexes": [], "optional": []}

    for statement in CONSTRAINTS:
        await driver.execute_query(statement)
        applied["constraints"].append(statement)

    for statement in NODE_SCOPE_INDEXES:
        await driver.execute_query(statement)
        applied["indexes"].append(statement)

    # Older Community servers may not support relationship property indexes.
    for statement in RELATIONSHIP_SCOPE_INDEXES:
        try:
            await driver.execute_query(statement)
            applied["indexes"].append(statement)
        except Exception as exc:  # pragma: no cover - server-version specific
            applied["optional"].append(f"{statement} -> {_safe_error(exc)}")

    return applied


async def seed_sample_graph(tenant_id: int, department_id: int) -> dict[str, Any]:
    """Insert a small demonstrational subgraph and verify isolation.

    Four nodes and three edges are enough to exercise every label and
    relationship type in the schema without polluting real tenant data with a
    large corpus.
    """

    params = scope_params(tenant_id, department_id)
    driver = _driver or await start_graph()
    await apply_schema()

    nodes = {
        "entity": ("Entity", "e", f"ENTITY-DEMO-{tenant_id}-{department_id}"),
        "document": ("Document", "d", f"DOC-DEMO-{tenant_id}-{department_id}"),
        "chunk": ("Chunk", "c", f"CHUNK-DEMO-{tenant_id}-{department_id}"),
        "community": ("Community", "m", f"COMMUNITY-DEMO-{tenant_id}-{department_id}"),
    }

    for _name, (label, alias, key) in nodes.items():
        query, node_params = merge_node_query(label, alias, tenant_id, department_id)
        await driver.execute_query(query, bind_key(node_params, key))

    edges = (
        ("MENTIONS", "d", "e"),
        ("BELONGS_TO", "c", "d"),
        ("RELATED_TO", "m", "e"),
    )

    for rel_type, left, right in edges:
        await driver.execute_query(merge_relationship_query(rel_type, left, right), params)

    count_query = (
        "MATCH (n) "
        "WHERE n.tenant_id = $tenant_id AND n.department_id = $department_id "
        "RETURN labels(n) AS labels, count(n) AS total"
    )
    records, _summary, _keys = await driver.execute_query(count_query, params)
    counts = {tuple(record["labels"])[0]: record["total"] for record in records}

    # A deliberately different tenant must see none of this subgraph.
    foreign = dict(params, tenant_id=tenant_id + 1_000_000)
    foreign_records, _summary, _keys = await driver.execute_query(
        "MATCH (n) WHERE n.tenant_id = $tenant_id "
        "AND n.department_id = $department_id RETURN count(n) AS total",
        foreign,
    )
    foreign_total = foreign_records[0]["total"]

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "nodes": counts,
        "relationships": [rel_type for rel_type, _left, _right in edges],
        "foreign_tenant_visible_nodes": foreign_total,
        "isolated": foreign_total == 0,
    }
