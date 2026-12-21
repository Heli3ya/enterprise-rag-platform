"""
Structured community summarisation for GraphRAG.

The LLM receives only facts already present in the graph (entity names,
types, descriptions, internal relationships and source document ids). Its
answer is parsed defensively against a strict JSON Schema; invalid output
never reaches pgvector. One call summarises a whole batch of communities so
a department with many communities does not pay one round-trip per cluster.

Validation uses stdlib dataclasses: importing this module must not require
the inference stack, which keeps the unit tests fast and deterministic.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable


SUMMARY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summaries"],
    "additionalProperties": False,
    "properties": {
        "summaries": {
            "type": "array",
            "minItems": 1,
            "maxItems": 8,
            "items": {
                "type": "object",
                "required": [
                    "community_id", "title", "summary_fa", "summary_en", "key_points",
                ],
                "additionalProperties": False,
                "properties": {
                    "community_id": {"type": "string", "minLength": 1},
                    "title": {"type": "string", "minLength": 1, "maxLength": 160},
                    "summary_fa": {"type": "string", "minLength": 1, "maxLength": 1200},
                    "summary_en": {"type": "string", "minLength": 1, "maxLength": 1200},
                    "key_points": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 5,
                        "items": {"type": "string", "maxLength": 200},
                    },
                },
            },
        },
    },
}

SUMMARY_SYSTEM_PROMPT = f"""You are an enterprise knowledge-graph analyst.
Return ONLY one JSON object that matches this JSON Schema exactly:

{json.dumps(SUMMARY_JSON_SCHEMA, ensure_ascii=False)}

Rules:
- Write `summary_fa` in natural Persian and `summary_en` in natural English. Both are required even when the source text is only in one language.
- Use only the supplied entities, relationships and document ids. Never invent a fact, a number, a person or a document.
- Each `community_id` must be copied verbatim from the request, and every requested community must appear exactly once.
- `title` names the theme of the community. `key_points` contains 1-5 short, distinct facts.
- Mention the source document ids inside the summaries so a reader can trace the claim, e.g. "اسناد ۱۲ و ۱۳" / "documents 12 and 13".
- If a community has no usable detail, still return a short honest summary such as "اطلاعات کافی در دسترس نیست" / "Not enough information available".
- No prose, no Markdown fence, no comments. The first character of your answer must be {{.
"""


@dataclass
class SummaryOut:
    community_id: str
    title: str
    summary_fa: str
    summary_en: str
    key_points: list[str] = field(default_factory=list)


def build_summary_prompt(communities: list[dict[str, Any]]) -> str:
    """Render every community as a compact, evidence-only block."""

    blocks = []

    for community in communities:
        lines = [
            f"[community_id={community['community_id']} "
            f"level={community.get('level', 0)} "
            f"parent={community.get('parent_id', '') or '-'} "
            f"size={community.get('size', 0)}]",
            "Entities:",
        ]

        for entity in community.get("entities", []):
            lines.append(
                f"- {entity.get('name', '')} ({entity.get('type', 'Entity')}): "
                f"{entity.get('description', '')}"
            )

        lines.append("Internal relationships:")
        for relation in community.get("relationships", []):
            lines.append(
                f"- {relation.get('source', '')} --[{relation.get('type', 'RELATED_TO')}, "
                f"w={relation.get('weight', 0)}]--> {relation.get('target', '')}"
            )

        lines.append(
            "Source document ids: "
            + (", ".join(str(item) for item in community.get("source_documents", [])) or "-")
        )
        blocks.append("\n".join(lines))

    return (
        SUMMARY_SYSTEM_PROMPT
        + "\n\n--- COMMUNITIES TO SUMMARISE ---\n"
        + "\n\n".join(blocks)
        + "\n\n--- END OF COMMUNITIES ---\n"
    )


def _text(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()[:maximum]


def parse_summary_response(payload: str) -> list[SummaryOut]:
    """Parse and validate one LLM answer, tolerating fences and preambles."""

    if not isinstance(payload, str) or not payload.strip():
        raise ValueError("empty summary response")

    text = payload.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in summary response")

    data, _end = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(data, dict):
        raise ValueError("summary response is not a JSON object")

    rows = data.get("summaries")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
        raise ValueError("summaries must be an array of 1-8 objects")

    result: list[SummaryOut] = []
    seen: set[str] = set()

    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("summary rows must be objects")

        community_id = _text(row.get("community_id"), "community_id", 120)
        if community_id in seen:
            raise ValueError("duplicate community_id in summary response")
        seen.add(community_id)

        key_points = row.get("key_points")
        if not isinstance(key_points, list) or not 1 <= len(key_points) <= 5:
            raise ValueError("key_points must contain 1-5 strings")
        if any(not isinstance(item, str) or not item.strip() for item in key_points):
            raise ValueError("key_points must contain non-empty strings")

        result.append(
            SummaryOut(
                community_id=community_id,
                title=_text(row.get("title"), "title", 160),
                summary_fa=_text(row.get("summary_fa"), "summary_fa", 1200),
                summary_en=_text(row.get("summary_en"), "summary_en", 1200),
                key_points=[item.strip()[:200] for item in key_points],
            )
        )

    return result


def build_community_contexts(
    snapshot: dict[str, Any],
    hierarchy: dict[str, Any],
    *,
    max_entities: int = 12,
    max_relationships: int = 20,
) -> list[dict[str, Any]]:
    """Join a graph snapshot with detected communities into LLM evidence.

    Only members of the same community and edges whose endpoints are both
    members are attached. That is what keeps one department's summary from
    borrowing facts from another community (or another department).
    """

    nodes = {
        str(node["key"]): node
        for node in snapshot.get("nodes", [])
    }
    edges = snapshot.get("edges", [])
    contexts: list[dict[str, Any]] = []

    for level in hierarchy.get("levels", []):
        for community in level:
            members = set(str(item) for item in community.get("members", []))
            entities = [
                {
                    "name": nodes[member].get("name", member),
                    "type": nodes[member].get("type", "Entity"),
                    "description": nodes[member].get("description", ""),
                }
                for member in sorted(members)
                if member in nodes
            ][:max_entities]

            relationships = [
                {
                    "source": nodes[edge["source"]].get("name", edge["source"]),
                    "target": nodes[edge["target"]].get("name", edge["target"]),
                    "type": edge.get("type", "RELATED_TO"),
                    "weight": edge.get("weight", 0.0),
                }
                for edge in edges
                if edge.get("source") in members and edge.get("target") in members
                and edge.get("source") in nodes and edge.get("target") in nodes
            ][:max_relationships]

            source_documents: set[int] = set()
            for member in members:
                if member in nodes:
                    source_documents.update(
                        int(item) for item in nodes[member].get("document_ids", [])
                    )

            contexts.append(
                {
                    "community_id": community["community_id"],
                    "level": int(community.get("level", 0)),
                    "parent_id": community.get("parent_id", ""),
                    "size": len(members),
                    "entities": entities,
                    "relationships": relationships,
                    "source_documents": sorted(source_documents),
                }
            )

    return contexts


def deterministic_summary(community: dict[str, Any]) -> SummaryOut:
    """Offline fallback: honest, structured, and free of invented facts."""

    names = [
        str(entity.get("name", ""))
        for entity in community.get("entities", [])
        if entity.get("name")
    ][:6]
    documents = [str(item) for item in community.get("source_documents", [])][:6]
    label = "، ".join(names) if names else "موجودیتهای این جامعه"
    refs_fa = "، ".join(documents) if documents else "بدون سند مرجع"
    refs_en = ", ".join(documents) if documents else "no source documents"

    return SummaryOut(
        community_id=str(community["community_id"]),
        title=(names[0] if names else "جامعه")[:160],
        summary_fa=(
            f"این جامعه شامل {community.get('size', len(names))} موجودیت مرتبط "
            f"({label}) است. اسناد مرجع: {refs_fa}."
        )[:1200],
        summary_en=(
            f"This community contains {community.get('size', len(names))} related "
            f"entities ({', '.join(names) if names else 'unnamed entities'}). "
            f"Source documents: {refs_en}."
        )[:1200],
        key_points=[f"{name}: {','.join(documents) or 'no source documents'}" for name in names[:5]]
        or ["No entity description available"],
    )


def summarize_communities(
    communities: list[dict[str, Any]],
    generate: Callable[..., str],
    embed: Callable[[list[str]], list[list[float]]],
    *,
    timeout: float | None = None,
    max_tokens: int | None = None,
    max_communities: int = 8,
) -> list[dict[str, Any]]:
    """
    One bounded LLM call for a batch, then one embedding call for all texts.

    Returns one row per requested community, in request order, with its
    vector. A malformed or short LLM answer raises ValueError so the caller
    can fall back to deterministic summaries without writing bad vectors.
    """

    if not communities:
        return []

    batch = communities[:max_communities]
    prompt = build_summary_prompt(batch)
    raw = generate(
        prompt,
        temperature=0,
        max_tokens=max_tokens or int(os.getenv("AI_GRAPH_SUMMARY_MAX_TOKENS", "600")),
        timeout=timeout,
    )
    summaries = parse_summary_response(raw)
    by_id = {summary.community_id: summary for summary in summaries}

    expected = [str(community["community_id"]) for community in batch]
    if set(by_id) != set(expected):
        raise ValueError("summary response does not cover exactly the requested communities")

    texts = [
        f"{by_id[community_id].title}\n"
        f"{by_id[community_id].summary_fa}\n"
        f"{by_id[community_id].summary_en}"
        for community_id in expected
    ]
    vectors = embed(texts)

    if len(vectors) != len(expected):
        raise ValueError("embedding count does not match summary count")

    result: list[dict[str, Any]] = []

    for community_id, vector in zip(expected, vectors):
        if len(vector) != 384:
            raise ValueError("summary embedding must have 384 dimensions")
        summary = by_id[community_id]
        result.append(
            {
                "community_id": community_id,
                "title": summary.title,
                "summary_fa": summary.summary_fa,
                "summary_en": summary.summary_en,
                "key_points": summary.key_points,
                "embedding": [float(value) for value in vector],
            }
        )

    return result
