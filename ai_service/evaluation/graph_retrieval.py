"""
GraphRAG retrieval path for the offline evaluation runner.

This module mirrors the production GraphRAG behaviour in
``api/services.py`` (``graph_retrieve`` + ``_graph_candidates`` +
``unified_retrieve``) so the multi-hop benchmark compares the same two
pipelines a user actually hits:

* plain RAG: ``retrieval.retrieve`` (hybrid vector + keyword + rerank)
* GraphRAG: the router-selected graph evidence (local 1..N-hop traversal
  or global community Map-Reduce) merged into the hybrid pool and
  reranked once more, with the same relevance-floor rules.

The only difference from Django is where the scoped chunk lookup happens:
the AI service reads the same PostgreSQL tables directly with the same
``tenant_id`` / ``department_id`` predicates.
"""

import logging
import os

from .prompt import RAG_CONTEXT_CHARS
from .retrieval import RERANK_CONTENT_LIMIT, retrieve
from query_router import query_terms, route_query


logger = logging.getLogger(__name__)

RAG_MIN_RERANK_SCORE = float(os.getenv("RAG_MIN_RERANK_SCORE", "-1.0"))
RAG_MIN_SEMANTIC_SIMILARITY = float(
    os.getenv("RAG_MIN_SEMANTIC_SIMILARITY", "0.0")
)
ARCHIVED_STATUS = "Archived"
GRAPH_CANDIDATE_SCORE = 0.85


def _prompt_excerpt(content):
    text = (content or "").strip()

    if len(text) <= RAG_CONTEXT_CHARS:
        return text

    return text[:RAG_CONTEXT_CHARS].rstrip() + " …"


def _scoped_chunk_rows(
    connection,
    tenant_id,
    department_ids,
    *,
    chunk_ids=None,
    document_ids=None,
):
    """Fetch chunks from PostgreSQL, strictly inside the requested scope."""

    rows = []
    seen = set()

    with connection.cursor() as cursor:
        clean_chunk_ids = []
        for value in chunk_ids or []:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in clean_chunk_ids:
                clean_chunk_ids.append(value)

        if clean_chunk_ids:
            cursor.execute(
                """
                SELECT c.id, c.content, c.chunk_index, d.id, d.title
                FROM documents_documentchunk AS c
                INNER JOIN documents_document AS d
                    ON c.document_id = d.id
                WHERE d.tenant_id = %s
                  AND d.department_id = ANY(%s)
                  AND c.is_active = TRUE
                  AND d.status <> %s
                  AND c.id = ANY(%s)
                ORDER BY c.id
                """,
                (
                    tenant_id,
                    list(department_ids),
                    ARCHIVED_STATUS,
                    clean_chunk_ids,
                ),
            )
            for row in cursor.fetchall():
                if row[0] in seen:
                    continue
                seen.add(row[0])
                rows.append(
                    {
                        "id": row[0],
                        "content": row[1],
                        "chunk_index": row[2],
                        "document_id": row[3],
                        "document_title": row[4],
                    }
                )

        clean_document_ids = []
        for value in document_ids or []:
            try:
                value = int(value)
            except (TypeError, ValueError):
                continue
            if value > 0 and value not in clean_document_ids:
                clean_document_ids.append(value)

        if clean_document_ids:
            cursor.execute(
                """
                SELECT DISTINCT ON (d.id)
                    c.id, c.content, c.chunk_index, d.id, d.title
                FROM documents_document AS d
                INNER JOIN documents_documentchunk AS c
                    ON c.document_id = d.id
                WHERE d.tenant_id = %s
                  AND d.department_id = ANY(%s)
                  AND d.id = ANY(%s)
                  AND c.is_active = TRUE
                  AND d.status <> %s
                ORDER BY d.id, c.chunk_index, c.id
                """,
                (
                    tenant_id,
                    list(department_ids),
                    clean_document_ids,
                    ARCHIVED_STATUS,
                ),
            )
            for row in cursor.fetchall():
                if row[0] in seen:
                    continue
                seen.add(row[0])
                rows.append(
                    {
                        "id": row[0],
                        "content": row[1],
                        "chunk_index": row[2],
                        "document_id": row[3],
                        "document_title": row[4],
                    }
                )

    return rows


def _graph_candidates(connection, payload, tenant_id, department_ids):
    """Turn graph evidence into reranker-ready candidates (Django parity)."""

    if not payload or payload.get("fallback"):
        return []

    route = payload.get("route")
    extras = {}

    if route == "local_graph":
        chunks = _scoped_chunk_rows(
            connection,
            tenant_id,
            department_ids,
            chunk_ids=payload.get("chunk_ids"),
        )
    elif route == "global_graph":
        pairs = []

        for context in payload.get("contexts") or []:
            if not isinstance(context, dict):
                continue
            pairs.append(
                (
                    context.get("text", ""),
                    context.get("document_ids") or [],
                )
            )

        chunks = _scoped_chunk_rows(
            connection,
            tenant_id,
            department_ids,
            document_ids=[
                value
                for _text, document_ids in pairs
                for value in document_ids
            ],
        )

        for chunk in chunks:
            blocks = [
                text
                for text, document_ids in pairs
                if chunk["document_id"] in document_ids
            ]
            if blocks:
                extras[chunk["id"]] = "\n".join(blocks[:3])
    else:
        return []

    candidates = []

    for chunk in chunks:
        content = extras.get(chunk["id"]) or chunk["content"]

        if extras.get(chunk["id"]):
            content = (
                f"{content}\n"
                f"منبع سند: {chunk['document_title']}\n"
                f"{_prompt_excerpt(chunk['content'])}"
            )

        candidates.append(
            {
                "chunk_id": chunk["id"],
                "content": content,
                "chunk_index": chunk["chunk_index"],
                "document_id": chunk["document_id"],
                "document_title": chunk["document_title"],
                "score": GRAPH_CANDIDATE_SCORE,
                "semantic_similarity": GRAPH_CANDIDATE_SCORE,
                "source": route,
                "floor_exempt": True,
            }
        )

    return candidates


def _finalize_ranking(query, candidates, limit, *, candidate_limit=5, rerank=None):
    """Rerank one pool, apply the relevance floor, cap the result.

    Mirrors ``api/services.py::_finalize_ranking`` for the evaluation
    environment (no AIServiceError path: the reranker is injected).
    """

    rerank_candidates = candidates[:candidate_limit]
    reranked_by_model = rerank is not None

    if rerank is not None:
        try:
            scores = rerank(
                query,
                [
                    (item.get("content") or "")[:RERANK_CONTENT_LIMIT]
                    for item in rerank_candidates
                ],
            )

            if scores and len(scores) == len(rerank_candidates):
                for item, rerank_score in zip(rerank_candidates, scores):
                    item["rerank_score"] = float(rerank_score)

                rerank_candidates.sort(
                    key=lambda item: item["rerank_score"],
                    reverse=True,
                )
            else:
                reranked_by_model = False
        except Exception as exc:
            logger.warning("Benchmark rerank failed: %s", exc)
            reranked_by_model = False

    if not reranked_by_model:
        for item in rerank_candidates:
            item.setdefault("rerank_score", item.get("score", 0.0))

    score_key = "rerank_score" if reranked_by_model else "semantic_similarity"
    floor = (
        RAG_MIN_RERANK_SCORE
        if reranked_by_model
        else RAG_MIN_SEMANTIC_SIMILARITY
    )

    literal = (query or "").strip().casefold()

    def is_literal_hit(item):
        return (
            len(literal) >= 3
            and literal in (item.get("content") or "").casefold()
        )

    kept = [
        item
        for item in rerank_candidates
        if (
            item.get("floor_exempt")
            or item.get(score_key, 0.0) >= floor
            or is_literal_hit(item)
        )
    ]

    return kept[:limit]


async def _graph_evidence(
    query,
    *,
    tenant_id,
    department_id,
    route,
    hops,
    limit,
    embed_query,
):
    """Collect scoped graph evidence for one route."""

    if route == "local_graph":
        import graph as graph_module

        if hops is None:
            try:
                # DKH-13 subtask 4: tuned cap first, legacy alias second.
                hops = int(
                    os.getenv(
                        "AI_GRAPH_MAX_HOPS",
                        os.getenv("AI_GRAPH_LOCAL_HOPS", "2"),
                    )
                )
            except ValueError:
                hops = 2
        hops = max(1, min(int(hops), 2))

        anchors = await graph_module.find_query_entities(
            tenant_id,
            department_id,
            query_terms(query),
            limit=8,
        )
        subgraph = await graph_module.local_graph_search(
            tenant_id,
            department_id,
            anchors,
            hops=hops,
            per_entity=max(2, limit * 2),
        )
        return {
            "route": route,
            "chunk_ids": subgraph["chunk_ids"],
            "document_ids": subgraph["document_ids"],
            "contexts": [],
            "trace": {
                "hops": hops,
                "anchors": len(anchors),
                "entities": len(subgraph["entities"]),
                "relationships": len(subgraph["relationships"]),
            },
        }

    if route == "global_graph":
        from global_graph_search import global_graph_search

        vector = list(embed_query(query))
        result = await global_graph_search(
            query,
            vector,
            tenant_id,
            department_id,
            limit=limit,
        )
        return {
            "route": route,
            "chunk_ids": [],
            "document_ids": result["document_ids"],
            "contexts": result["contexts"],
            "trace": {"communities": len(result["communities"])},
        }

    return {
        "route": "hybrid",
        "chunk_ids": [],
        "document_ids": [],
        "contexts": [],
        "trace": {},
    }


async def retrieve_graph(
    connection,
    query,
    *,
    tenant_id,
    department_ids,
    limit=5,
    embed_query=None,
    rerank=None,
    route=None,
    hops=None,
):
    """GraphRAG retrieval: hybrid + routed graph evidence, one rerank pass.

    Returns ``(results, trace)``. ``route`` overrides the router when a
    benchmark sample pins a path (the production endpoint exposes the
    same override); otherwise the deterministic router decides.
    """

    if not query or not query.strip():
        return [], {"route": "hybrid"}

    if tenant_id is None or not department_ids:
        raise ValueError("tenant_id and at least one department id are required.")

    if embed_query is None:
        raise ValueError("embed_query callable is required.")

    decision = route_query(query)
    selected = route if route in ("hybrid", "local_graph", "global_graph") else decision["route"]

    trace = {
        "route": selected,
        "router": decision,
        "fallback": False,
        "error": None,
        "entities": 0,
        "relationships": 0,
        "communities": 0,
        "chunk_ids": [],
        "document_ids": [],
    }

    hybrid_results = retrieve(
        connection,
        query,
        tenant_id=tenant_id,
        department_ids=department_ids,
        limit=limit,
        embed_query=embed_query,
        rerank=rerank,
    )

    if selected == "hybrid":
        return hybrid_results, trace

    try:
        evidence = await _graph_evidence(
            query,
            tenant_id=tenant_id,
            department_id=int(department_ids[0]),
            route=selected,
            hops=hops,
            limit=limit,
            embed_query=embed_query,
        )
    except Exception as exc:
        trace["fallback"] = True
        trace["error"] = f"{type(exc).__name__}: {exc}"[:300]
        return hybrid_results, trace

    evidence_trace = evidence.pop("trace", {})
    trace["entities"] = evidence_trace.get("entities", 0)
    trace["relationships"] = evidence_trace.get("relationships", 0)
    trace["communities"] = evidence_trace.get("communities", 0)
    trace["chunk_ids"] = list(evidence.get("chunk_ids", []))[:50]
    trace["document_ids"] = list(evidence.get("document_ids", []))[:50]
    if "hops" in evidence_trace:
        trace["hops"] = evidence_trace["hops"]
    if "anchors" in evidence_trace:
        trace["anchors"] = evidence_trace["anchors"]

    graph_candidates = _graph_candidates(
        connection,
        evidence,
        tenant_id,
        department_ids,
    )

    if not graph_candidates:
        return hybrid_results, trace

    by_chunk = {item["chunk_id"]: item for item in hybrid_results}

    for item in graph_candidates:
        current = by_chunk.get(item["chunk_id"])
        if current is None or item["score"] > current["score"]:
            by_chunk[item["chunk_id"]] = item

    merged = sorted(
        by_chunk.values(),
        key=lambda item: item["score"],
        reverse=True,
    )

    results = _finalize_ranking(
        query,
        merged,
        limit,
        candidate_limit=max(5, min(len(merged), 12)),
        rerank=rerank,
    )

    return results, trace
