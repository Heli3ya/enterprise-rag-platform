"""
Subtask 3 — Global Graph Search with a Map-Reduce style aggregation.

The map step works over communities that were already summarised and
embedded by the community task. It re-reads and embeds nothing: one scoped
pgvector query fetches the nearest communities, each community is mapped
independently (in parallel) to a bounded evidence card, and the reduce step
merges the cards into one documented context.

Why no extra LLM call per community:
    Generation on the local CPU model costs tens of seconds. The community
    summaries already contain the model's key points and document
    provenance, so a second generation round would multiply latency without
    adding evidence. The final answer LLM (called by Django after reranking)
    is the single synthesis point.

Security:
    The SQL filters tenant_id and department_id in the WHERE clause with
    bound parameters. The table name is a module constant, never user input.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from entity_resolution import normalize_persian


# Lazy wrappers keep this module importable in unit tests where the
# database driver is not installed. Importing `db` at module scope would
# make even a pure map/reduce test depend on psycopg2.
def get_db_connection():
    from db import get_db_connection as _get_db_connection  # noqa: PLC0415

    return _get_db_connection()


def release_db_connection(connection, *, discard=False):
    from db import release_db_connection as _release  # noqa: PLC0415

    return _release(connection, discard=discard)


COMMUNITY_TABLE = "documents_graphcommunitysummary"

MAX_KEY_POINTS_PER_COMMUNITY = 6
MAX_KEY_POINTS_TOTAL = 12
SUMMARY_EXCERPT_CHARS = 420


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except ValueError:
            return [value]
        return loaded if isinstance(loaded, list) else []
    return []


def _valid_scope_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def search_communities(
    vector: list[float],
    tenant_id: int,
    department_id: int,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Cosine-search only this tenant/department's community summaries."""

    if not _valid_scope_id(tenant_id) or not _valid_scope_id(department_id):
        raise ValueError("tenant_id and department_id must be positive")
    if len(vector) != 384:
        raise ValueError("query vector must have 384 dimensions")

    literal = "[" + ",".join(str(float(value)) for value in vector) + "]"
    bound = max(1, min(int(limit), 20))

    connection = None
    discard = False

    try:
        connection = get_db_connection()

        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT community_id, level, title, summary_fa, summary_en, "
                f"key_points, source_documents, "
                f"1 - (summary_vector <=> %s::vector) AS similarity "
                f"FROM {COMMUNITY_TABLE} "
                "WHERE tenant_id = %s AND department_id = %s "
                "ORDER BY summary_vector <=> %s::vector LIMIT %s",
                (literal, tenant_id, department_id, literal, bound),
            )
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    except Exception:
        discard = connection is not None
        raise

    finally:
        if connection is not None:
            release_db_connection(connection, discard=discard)


def map_community(row: dict[str, Any], query: str = "") -> dict[str, Any]:
    """Turn one community row into a bounded, self-contained evidence card."""

    raw_points = _as_list(row.get("key_points"))
    key_points = []

    for point in raw_points:
        text = " ".join(str(point).split())[:300]
        if not text:
            continue
        fingerprint = normalize_persian(text)
        if fingerprint and fingerprint not in {
            normalize_persian(item) for item in key_points
        }:
            key_points.append(text)
        if len(key_points) >= MAX_KEY_POINTS_PER_COMMUNITY:
            break

    if not key_points:
        # Deterministic fallback for evidence-only summaries produced when
        # the LLM timed out during community rebuilding.
        fallback = " ".join(
            str(row.get("summary_fa") or row.get("summary_en") or "").split()
        )[:SUMMARY_EXCERPT_CHARS]
        if fallback:
            key_points = [fallback]

    document_ids = []
    for value in _as_list(row.get("source_documents")):
        try:
            document_id = int(value)
        except (TypeError, ValueError):
            continue
        if document_id > 0 and document_id not in document_ids:
            document_ids.append(document_id)

    title = " ".join(str(row.get("title") or "").split())[:200]
    summary = " ".join(
        str(row.get("summary_fa") or row.get("summary_en") or "").split()
    )[:SUMMARY_EXCERPT_CHARS]

    text_parts = [f"جامعه {row.get('community_id', '')}: {title}"]
    text_parts.extend(f"- {point}" for point in key_points)
    if summary and summary not in key_points:
        text_parts.append(f"خلاصه: {summary}")
    text_parts.append("اسناد مرتبط: " + ", ".join(str(value) for value in document_ids))

    try:
        similarity = round(float(row.get("similarity", 0.0)), 4)
    except (TypeError, ValueError):
        similarity = 0.0

    return {
        "community_id": str(row.get("community_id", "")),
        "level": int(row.get("level", 0) or 0),
        "title": title,
        "similarity": similarity,
        "key_points": key_points,
        "document_ids": document_ids,
        "text": "\n".join(text_parts),
    }


def reduce_communities(
    mapped: list[dict[str, Any]],
    *,
    max_points: int = MAX_KEY_POINTS_TOTAL,
) -> dict[str, Any]:
    """Merge parallel map results into one deduplicated, ordered context."""

    ordered = sorted(
        mapped,
        key=lambda item: (-float(item.get("similarity", 0.0)), str(item.get("community_id", ""))),
    )

    seen_points: set[str] = set()
    key_points: list[str] = []
    document_ids: list[int] = []
    contexts: list[dict[str, Any]] = []

    for item in ordered:
        points = []
        for point in item.get("key_points", []):
            fingerprint = normalize_persian(point)
            if not fingerprint or fingerprint in seen_points:
                continue
            seen_points.add(fingerprint)
            points.append(point)

        if not points and not item.get("document_ids"):
            continue

        item["key_points"] = points
        contexts.append(item)

        for point in points:
            if len(key_points) >= max_points:
                break
            key_points.append(point)

        for document_id in item.get("document_ids", []):
            if document_id not in document_ids:
                document_ids.append(document_id)

    return {
        "communities": contexts,
        "contexts": contexts,
        "key_points": key_points[:max_points],
        "document_ids": document_ids,
    }


async def global_graph_search(
    query: str,
    vector: list[float],
    tenant_id: int,
    department_id: int,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """Scoped pgvector search + parallel map + deterministic reduce."""

    if limit is None:
        try:
            limit = int(os.getenv("AI_GRAPH_GLOBAL_LIMIT", "5"))
        except ValueError:
            limit = 5

    rows = await asyncio.to_thread(
        search_communities,
        vector,
        tenant_id,
        department_id,
        limit,
    )

    mapped = await asyncio.gather(
        *(
            asyncio.to_thread(map_community, row, query)
            for row in rows
        )
    )

    result = reduce_communities(list(mapped))
    result.update(
        {
            "tenant_id": tenant_id,
            "department_id": department_id,
        }
    )
    return result
