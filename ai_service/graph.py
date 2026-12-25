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


# ---------------------------------------------------------------------------
# Extraction pipeline writes: provenance and lifecycle-aware cleanup
# ---------------------------------------------------------------------------

_schema_ready = False


async def ensure_schema_once() -> None:
    """Apply DDL once per process; every later call is a cheap local check."""

    global _schema_ready

    if not _schema_ready:
        await apply_schema()
        _schema_ready = True


async def upsert_extracted_graph(
    *,
    tenant_id: int,
    department_id: int,
    document_id: int,
    chunk_ids: list[int],
    entities: list[dict[str, Any]],
    relationships: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Persist resolved entities and their edges with document provenance.

    ``document_ids`` on a node is the lifecycle handle: when a version is
    archived or deleted, the worker removes that one id and only deletes
    the node if no live document still references it.
    """

    params = scope_params(tenant_id, department_id)
    if document_id <= 0:
        raise GraphScopeError("document_id must be positive")

    driver = _driver or await start_graph()
    await ensure_schema_once()

    keys: dict[str, str] = {}

    for entity in entities:
        node_key = entity.get("node_key")
        name = entity.get("name")
        kind = entity.get("type")

        if not isinstance(node_key, str) or not node_key:
            raise GraphScopeError("entity node_key is required")
        if not isinstance(kind, str) or not kind.isalnum():
            raise GraphScopeError(f"invalid entity type: {kind}")
        if not isinstance(name, str) or not name:
            raise GraphScopeError("entity name is required")

        # Extracted business types (Contract, Person, ...) are stored as a
        # property on the generic `Entity` label. The four graph labels stay
        # stable, so the schema and its constraints never need a migration
        # when a new business type is introduced.
        query = (
            "MERGE (n:Entity {"
            "tenant_id: $tenant_id, department_id: $department_id, "
            "entity_id: $node_key"
            "}) "
            "SET n.name = $name, n.entity_type = $kind, "
            "n.description = $description, n.aliases = $aliases, "
            "n.document_ids = CASE WHEN $document_id IN coalesce(n.document_ids, []) "
            "THEN coalesce(n.document_ids, []) "
            "ELSE coalesce(n.document_ids, []) + $document_id END, "
            "n.chunk_ids = CASE WHEN $chunk_id IN coalesce(n.chunk_ids, []) "
            "THEN coalesce(n.chunk_ids, []) "
            "ELSE coalesce(n.chunk_ids, []) + $chunk_id END, "
            "n.updated_at = datetime()"
        )

        await driver.execute_query(
            query,
            dict(
                params,
                node_key=node_key,
                name=name,
                kind=kind,
                description=str(entity.get("description", ""))[:500],
                aliases=list(entity.get("aliases", []))[:20],
                document_id=document_id,
                chunk_id=chunk_ids[0] if chunk_ids else 0,
            ),
        )
        keys[name] = node_key

    edge_count = 0

    for relation in relationships:
        kind = relation.get("type")
        if kind not in RELATIONSHIP_TYPES:
            raise GraphScopeError(f"unknown relationship type: {kind}")

        source_key = keys.get(relation.get("source"))
        target_key = keys.get(relation.get("target"))

        if not source_key or not target_key:
            continue

        query = (
            "MATCH (a {tenant_id: $tenant_id, department_id: $department_id, "
            "entity_id: $source_key}) "
            "MATCH (b {tenant_id: $tenant_id, department_id: $department_id, "
            "entity_id: $target_key}) "
            f"MERGE (a)-[r:{kind} {{"
            "tenant_id: $tenant_id, department_id: $department_id, "
            "document_id: $document_id"
            "}]->(b) "
            "SET r.weight = $weight, r.updated_at = datetime()"
        )

        await driver.execute_query(
            query,
            dict(
                params,
                source_key=source_key,
                target_key=target_key,
                document_id=document_id,
                weight=float(relation.get("weight", 0.0)),
            ),
        )
        edge_count += 1

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "document_id": document_id,
        "entities_written": len(entities),
        "relationships_written": edge_count,
    }


async def cleanup_document_graph(
    *,
    tenant_id: int,
    department_id: int,
    document_id: int,
    chunk_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Remove one document's graph footprint without deleting shared entities.

    The graph is a projection of live documents. A node is kept as long as
    at least one other document still references it; orphaned nodes and
    every edge attached to them disappear in the same transaction.
    """

    params = scope_params(tenant_id, department_id)
    if document_id <= 0:
        raise GraphScopeError("document_id must be positive")

    driver = _driver or await start_graph()
    await ensure_schema_once()

    detached, _summary, _keys = await driver.execute_query(
        "MATCH (n) "
        "WHERE n.tenant_id = $tenant_id AND n.department_id = $department_id "
        "AND $document_id IN coalesce(n.document_ids, []) "
        "SET n.document_ids = [id IN n.document_ids WHERE id <> $document_id], "
        "    n.chunk_ids = [id IN coalesce(n.chunk_ids, []) "
        "                  WHERE NOT id IN $chunk_ids], "
        "    n.updated_at = datetime() "
        "RETURN count(n) AS total",
        dict(params, document_id=document_id, chunk_ids=list(chunk_ids or [])),
    )

    # Edges carry their own document_id. Removing only orphan nodes would
    # leave a deleted (or archived) version's edges alive whenever both
    # endpoints are still referenced by a newer version.
    edges, _summary, _keys = await driver.execute_query(
        "MATCH ()-[r]->() "
        "WHERE r.tenant_id = $tenant_id AND r.department_id = $department_id "
        "AND r.document_id = $document_id "
        "DELETE r "
        "RETURN count(r) AS total",
        dict(params, document_id=document_id),
    )

    orphans, _summary, _keys = await driver.execute_query(
        "MATCH (n) "
        "WHERE n.tenant_id = $tenant_id AND n.department_id = $department_id "
        "AND NOT n:Chunk AND NOT n:Document "
        "AND size(coalesce(n.document_ids, [])) = 0 "
        "DETACH DELETE n "
        "RETURN count(n) AS total",
        params,
    )

    chunks, _summary, _keys = await driver.execute_query(
        "MATCH (c:Chunk) "
        "WHERE c.tenant_id = $tenant_id AND c.department_id = $department_id "
        "AND c.document_id = $document_id "
        "DETACH DELETE c "
        "RETURN count(c) AS total",
        dict(params, document_id=document_id),
    )

    documents, _summary, _keys = await driver.execute_query(
        "MATCH (d:Document) "
        "WHERE d.tenant_id = $tenant_id AND d.department_id = $department_id "
        "AND d.document_id = $document_id "
        "DETACH DELETE d "
        "RETURN count(d) AS total",
        dict(params, document_id=document_id),
    )

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "document_id": document_id,
        "nodes_detached": detached[0]["total"] if detached else 0,
        "relationships_deleted": edges[0]["total"] if edges else 0,
        "orphans_deleted": orphans[0]["total"] if orphans else 0,
        "chunks_deleted": chunks[0]["total"] if chunks else 0,
        "documents_deleted": documents[0]["total"] if documents else 0,
    }


# ---------------------------------------------------------------------------
# Community detection: scoped graph snapshot and hierarchy write-back
# ---------------------------------------------------------------------------


async def community_graph_snapshot(
    tenant_id: int,
    department_id: int,
) -> dict[str, Any]:
    """Read only the extracted subgraph of one tenant/department pair.

    Seed/demo nodes without an ``entity_type`` are deliberately excluded:
    they are schema probes, not document content. Edge weights are averaged
    across source documents so one verbose document cannot dominate the
    clustering simply by mentioning a pair more often.
    """

    params = scope_params(tenant_id, department_id)
    driver = _driver or await start_graph()
    await ensure_schema_once()

    node_records, _summary, _keys = await driver.execute_query(
        "MATCH (n:Entity) "
        "WHERE n.tenant_id = $tenant_id AND n.department_id = $department_id "
        "AND n.entity_type IS NOT NULL "
        "RETURN n.entity_id AS key, coalesce(n.name, n.entity_id) AS name, "
        "n.entity_type AS kind, coalesce(n.description, '') AS description, "
        "coalesce(n.document_ids, []) AS document_ids "
        "ORDER BY key",
        params,
    )
    edge_records, _summary, _keys = await driver.execute_query(
        "MATCH (a:Entity)-[r]->(b:Entity) "
        "WHERE a.tenant_id = $tenant_id AND a.department_id = $department_id "
        "AND b.tenant_id = $tenant_id AND b.department_id = $department_id "
        "AND a.entity_type IS NOT NULL AND b.entity_type IS NOT NULL "
        "RETURN a.entity_id AS source, b.entity_id AS target, "
        "type(r) AS kind, coalesce(r.weight, 0.5) AS weight, "
        "coalesce(r.document_id, 0) AS document_id",
        params,
    )

    nodes = [
        {
            "key": record["key"],
            "name": record["name"],
            "type": record["kind"],
            "description": record["description"],
            "document_ids": [int(item) for item in record["document_ids"]],
        }
        for record in node_records
    ]

    aggregated: dict[tuple[str, str], dict[str, Any]] = {}

    for record in edge_records:
        source, target = record["source"], record["target"]
        if source == target:
            continue
        key = (source, target)
        item = aggregated.setdefault(
            key, {"total": 0.0, "count": 0, "type": record["kind"], "documents": set()}
        )
        try:
            item["total"] += float(record["weight"])
        except (TypeError, ValueError):
            item["total"] += 0.5
        item["count"] += 1
        item["documents"].add(int(record["document_id"]))

    edges = [
        {
            "source": source,
            "target": target,
            "type": item["type"],
            "weight": item["total"] / item["count"],
            "document_ids": sorted(item["documents"]),
        }
        for (source, target), item in aggregated.items()
    ]

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "nodes": nodes,
        "edges": edges,
    }


async def write_community_hierarchy(
    tenant_id: int,
    department_id: int,
    hierarchy: dict[str, Any],
) -> dict[str, Any]:
    """Persist community ids and levels onto entities and Community nodes.

    Every statement is scoped by tenant/department parameters. ``CONTAINS``
    is a fixed literal chosen by us (never caller input); all variable values
    travel as parameters, the same rule as the rest of this module.
    """

    params = scope_params(tenant_id, department_id)
    driver = _driver or await start_graph()
    await ensure_schema_once()

    levels = hierarchy.get("levels", [])
    if not isinstance(levels, list):
        raise GraphScopeError("levels must be an array")

    # Validate the whole payload before touching the graph: a foreign
    # community id must abort the write without even clearing this scope's
    # previous membership edges.
    community_ids = []
    for level in levels:
        if not isinstance(level, list):
            raise GraphScopeError("each level must be an array")
        for community in level:
            if not isinstance(community, dict):
                raise GraphScopeError("each community must be an object")
            community_id = community.get("community_id")
            if not isinstance(community_id, str) or not community_id:
                raise GraphScopeError("community_id is required")
            if not community_id.startswith(f"{tenant_id}:{department_id}:L"):
                raise GraphScopeError("community_id is outside the requested scope")
            community_ids.append(community_id)

    # Idempotent rewrite: remove only this scope's stale community nodes
    # and membership edges. A finer-grained rebuild must not leave the
    # previous run's clusters behind as phantom communities.
    await driver.execute_query(
        "MATCH (m:Community)-[r:CONTAINS]->(:Entity) "
        "WHERE r.tenant_id = $tenant_id AND r.department_id = $department_id "
        "DELETE r",
        params,
    )
    await driver.execute_query(
        "MATCH (m:Community) "
        "WHERE m.tenant_id = $tenant_id AND m.department_id = $department_id "
        "AND NOT m.community_id IN $community_ids "
        "DETACH DELETE m",
        dict(params, community_ids=community_ids),
    )

    communities_written = 0
    memberships = 0

    for level in levels:
        if not isinstance(level, list):
            raise GraphScopeError("each level must be an array")

        for community in level:
            community_id = community.get("community_id")
            if not isinstance(community_id, str) or not community_id:
                raise GraphScopeError("community_id is required")
            if not community_id.startswith(f"{tenant_id}:{department_id}:L"):
                raise GraphScopeError("community_id is outside the requested scope")

            await driver.execute_query(
                "MERGE (m:Community {"
                "tenant_id: $tenant_id, department_id: $department_id, "
                "community_id: $community_id"
                "}) "
                "SET m.level = $level, m.parent_community_id = $parent_id, "
                "m.member_count = $member_count, m.internal_weight = $internal_weight, "
                "m.score = $score, m.updated_at = datetime()",
                dict(
                    params,
                    community_id=community_id,
                    level=int(community.get("level", 0)),
                    parent_id=str(community.get("parent_id", "") or ""),
                    member_count=int(community.get("size", 0)),
                    internal_weight=float(community.get("internal_weight", 0.0)),
                    score=float(community.get("score", 0.0)),
                ),
            )
            communities_written += 1

            members = list(community.get("members", []))
            for member in members:
                await driver.execute_query(
                    "MATCH (e:Entity {"
                    "tenant_id: $tenant_id, department_id: $department_id, "
                    "entity_id: $entity_id"
                    "}) "
                    "SET e.community_id = CASE WHEN coalesce(e.community_level, -1) <= $level "
                    "THEN $community_id ELSE e.community_id END, "
                    "e.parent_community_id = CASE WHEN coalesce(e.community_level, -1) <= $level "
                    "THEN $parent_id ELSE e.parent_community_id END, "
                    "e.community_level = CASE WHEN coalesce(e.community_level, -1) <= $level "
                    "THEN $level ELSE e.community_level END, "
                    "e.community_ids = CASE WHEN $community_id IN coalesce(e.community_ids, []) "
                    "THEN coalesce(e.community_ids, []) "
                    "ELSE coalesce(e.community_ids, []) + $community_id END, "
                    "e.community_updated_at = datetime()",
                    dict(
                        params,
                        entity_id=member,
                        community_id=community_id,
                        parent_id=str(community.get("parent_id", "") or ""),
                        level=int(community.get("level", 0)),
                    ),
                )
                await driver.execute_query(
                    "MATCH (m:Community {"
                    "tenant_id: $tenant_id, department_id: $department_id, "
                    "community_id: $community_id"
                    "}) "
                    "MATCH (e:Entity {"
                    "tenant_id: $tenant_id, department_id: $department_id, "
                    "entity_id: $entity_id"
                    "}) "
                    "MERGE (m)-[r:CONTAINS {"
                    "tenant_id: $tenant_id, department_id: $department_id, "
                    "community_id: $community_id"
                    "}]->(e)",
                    dict(params, community_id=community_id, entity_id=member),
                )
                memberships += 1

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "levels": len(levels),
        "communities_written": communities_written,
        "memberships_written": memberships,
    }


# ---------------------------------------------------------------------------
# Retrieval: query entity lookup and bounded 1-2 hop local traversal
# ---------------------------------------------------------------------------


async def find_query_entities(
    tenant_id: int,
    department_id: int,
    terms: list[str],
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Match query tokens to entity names/aliases inside one scope.

    Both the node properties and every parameter are scoped. A token from
    another department can never match because its nodes carry a different
    ``department_id``; the query never reads the graph unscoped.
    """

    params = scope_params(tenant_id, department_id)

    clean_terms = [
        str(term).casefold().strip()
        for term in (terms or [])
        if isinstance(term, str) and term.strip()
    ][:20]

    if not clean_terms:
        return []

    driver = _driver or await start_graph()
    await ensure_schema_once()

    rows, _summary, _keys = await driver.execute_query(
        "MATCH (e:Entity) "
        "WHERE e.tenant_id = $tenant_id AND e.department_id = $department_id "
        "AND ("
        "  any(term IN $terms WHERE toLower(coalesce(e.name, '')) CONTAINS term) "
        "  OR any(term IN $terms WHERE "
        "       any(a IN coalesce(e.aliases, []) WHERE toLower(a) CONTAINS term)) "
        ") "
        "RETURN e.entity_id AS key, e.name AS name, e.entity_type AS kind, "
        "coalesce(e.document_ids, []) AS document_ids, "
        "coalesce(e.chunk_ids, []) AS chunk_ids "
        "ORDER BY size(coalesce(e.document_ids, [])) DESC "
        "LIMIT $limit",
        dict(params, terms=clean_terms, limit=max(1, min(int(limit), 20))),
    )

    return [
        {
            "key": row["key"],
            "name": row["name"],
            "kind": row.get("kind"),
            "document_ids": [int(value) for value in row.get("document_ids", [])],
            "chunk_ids": [int(value) for value in row.get("chunk_ids", [])],
        }
        for row in rows
        if row.get("key")
    ]


async def local_graph_search(
    tenant_id: int,
    department_id: int,
    anchors: list[dict[str, Any]],
    *,
    hops: int = 2,
    per_entity: int = 8,
) -> dict[str, Any]:
    """Expand each anchor into a bounded, fully scoped local subgraph.

    The traversal uses one fixed Cypher template. ``hops`` is validated
    against a whitelist and only arrives as a literal in a relation-length
    pattern; every value, including node keys, travels as a parameter.
    """

    params = scope_params(tenant_id, department_id)

    if hops not in (1, 2, 3):
        raise GraphScopeError("hops must be between 1 and 3")

    clean_anchors = [
        anchor
        for anchor in (anchors or [])
        if isinstance(anchor, dict) and isinstance(anchor.get("key"), str) and anchor["key"]
    ][:10]

    if not clean_anchors:
        return {
            "tenant_id": tenant_id,
            "department_id": department_id,
            "hops": hops,
            "entities": [],
            "relationships": [],
            "chunk_ids": [],
            "document_ids": [],
        }

    driver = _driver or await start_graph()
    await ensure_schema_once()

    query = (
        "MATCH (start:Entity {"
        "tenant_id: $tenant_id, department_id: $department_id, "
        "entity_id: $key"
        "}) "
        f"OPTIONAL MATCH path = (start)-[rels*1..{hops}]-(neighbor:Entity) "
        "WHERE neighbor.tenant_id = $tenant_id "
        "AND neighbor.department_id = $department_id "
        "AND all(r IN rels WHERE "
        "r.tenant_id = $tenant_id AND r.department_id = $department_id) "
        "WITH start, path "
        "RETURN "
        "[node IN CASE WHEN path IS NULL THEN [start] ELSE nodes(path) END | {"
        "key: node.entity_id, name: node.name, kind: node.entity_type, "
        "document_ids: coalesce(node.document_ids, []), "
        "chunk_ids: coalesce(node.chunk_ids, [])"
        "}] AS nodes, "
        "[r IN CASE WHEN path IS NULL THEN [] ELSE relationships(path) END | {"
        "source: startNode(r).entity_id, target: endNode(r).entity_id, "
        "type: type(r), document_id: r.document_id"
        "}] AS links "
        "ORDER BY size(nodes) ASC "
        "LIMIT $per_entity"
    )

    entities: dict[str, dict[str, Any]] = {}
    relationships: dict[tuple, dict[str, Any]] = {}

    for anchor in clean_anchors:
        # The anchor is only trusted once the scoped MATCH proves it exists
        # in this tenant/department: a foreign anchor key must contribute
        # no node, chunk or document id at all.
        rows, _summary, _keys = await driver.execute_query(
            query,
            dict(
                params,
                key=anchor["key"],
                per_entity=max(1, min(int(per_entity), 50)),
            ),
        )

        for row in rows:
            for node in row.get("nodes", []):
                key = node.get("key")
                if not key:
                    continue

                current = entities.setdefault(
                    key,
                    {
                        "key": key,
                        "name": node.get("name", ""),
                        "kind": node.get("kind"),
                        "document_ids": [],
                        "chunk_ids": [],
                    },
                )

                for field in ("document_ids", "chunk_ids"):
                    for value in node.get(field, []):
                        value = int(value)
                        if value not in current[field]:
                            current[field].append(value)

            for link in row.get("links", []):
                signature = (
                    link.get("source"),
                    link.get("type"),
                    link.get("target"),
                    link.get("document_id"),
                )
                if signature in relationships:
                    continue

                relationships[signature] = {
                    "source": link.get("source"),
                    "type": link.get("type"),
                    "target": link.get("target"),
                    "document_id": int(link.get("document_id", 0) or 0),
                }

    chunk_ids: list[int] = []
    document_ids: list[int] = []

    for entity in entities.values():
        for value in entity["chunk_ids"]:
            if value not in chunk_ids:
                chunk_ids.append(value)
        for value in entity["document_ids"]:
            if value not in document_ids:
                document_ids.append(value)

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "hops": hops,
        "entities": sorted(
            entities.values(),
            key=lambda item: (-len(item["chunk_ids"]), str(item["key"])),
        ),
        "relationships": list(relationships.values()),
        "chunk_ids": chunk_ids,
        "document_ids": document_ids,
    }
