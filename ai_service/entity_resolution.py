"""
Deterministic Persian normalisation and embedding-based entity resolution.

An LLM may write the same entity as «قرارداد BR-2026-118», «قرارداد  BR-2026-۱۱۸» or with Arabic yeh/kaf. Those must become one graph node. Normalisation is deterministic and cheap; the vector threshold is only used afterwards for near-duplicates that spelling rules cannot catch.
"""

from __future__ import annotations

import math
import os
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from extraction import EntityOut, RelationshipOut, ExtractionResult


_ARABIC_TO_PERSIAN = str.maketrans({
    "ي": "ی",  # Arabic yeh
    "ك": "ک",  # Arabic kaf
    "٫": ".",
    "٬": ",",
})
_DIGITS = str.maketrans({
    "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
    "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
    "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
})


@dataclass
class ResolvedEntity:
    name: str
    type: str
    description: str
    aliases: list[str] = field(default_factory=list)
    score: float = 1.0


def normalize_persian(value: str) -> str:
    """Canonical form used for matching; the original is kept for display."""

    if not isinstance(value, str):
        raise ValueError("entity name must be a string")

    text = unicodedata.normalize("NFKC", value)
    text = text.translate(_ARABIC_TO_PERSIAN).translate(_DIGITS)
    text = text.replace("\u200c", "").replace("\u200d", "")  # نیمفاصله / ZWJ
    text = text.lower()
    return " ".join(text.split())


def entity_key(name: str, entity_type: str, tenant_id: int, department_id: int) -> str:
    """Stable node key, scoped so two tenants cannot collide."""

    if tenant_id <= 0 or department_id <= 0:
        raise ValueError("tenant_id and department_id must be positive")

    return f"{tenant_id}:{department_id}:{entity_type}:{normalize_persian(name)}"


def similarity_threshold() -> float:
    try:
        value = float(os.getenv("AI_GRAPH_ENTITY_THRESHOLD", "0.92"))
    except ValueError:
        value = 0.92
    return max(0.5, min(value, 1.0))


def cosine_similarity(left: Iterable[float], right: Iterable[float]) -> float:
    a = list(left)
    b = list(right)

    if len(a) != len(b) or not a:
        return 0.0

    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))

    if not na or not nb:
        return 0.0

    return dot / (na * nb)


Embedder = Callable[[list[str]], list[list[float]]]


def resolve_entities(
    extraction: ExtractionResult,
    embedder: Embedder,
    *,
    tenant_id: int,
    department_id: int,
    threshold: float | None = None,
) -> tuple[list[ResolvedEntity], dict[str, str], dict[str, str]]:
    """
    Merge near-duplicate entities and remap relationship endpoints.

    Returns the resolved entities, a map from every original name to its
    canonical name, and a map to canonical node keys (for the graph writer).
    """

    if not extraction.entities:
        return [], {}, {}

    limit = similarity_threshold() if threshold is None else threshold
    names = [normalize_persian(entity.name) for entity in extraction.entities]
    vectors = embedder(names)

    if len(vectors) != len(names):
        raise ValueError("embedder must return one vector per entity")

    clusters: list[tuple[ResolvedEntity, list[float]]] = []
    canonical_by_original: dict[str, str] = {}
    key_by_canonical: dict[str, str] = {}

    for entity, name, vector in zip(extraction.entities, names, vectors):
        best_index = None
        best_score = 0.0

        for index, (candidate, candidate_vector) in enumerate(clusters):
            if candidate.type != entity.type:
                continue

            score = cosine_similarity(vector, candidate_vector)

            if score >= limit and score > best_score:
                best_index, best_score = index, score

        if best_index is None:
            resolved = ResolvedEntity(
                name=entity.name,
                type=entity.type,
                description=entity.description,
            )
            clusters.append((resolved, vector))
            canonical = entity.name
        else:
            resolved, _ = clusters[best_index]
            if entity.name not in resolved.aliases and entity.name != resolved.name:
                resolved.aliases.append(entity.name)
            if entity.description and entity.description not in resolved.description:
                resolved.description = f"{resolved.description} {entity.description}".strip()
            resolved.score = max(resolved.score, best_score)
            canonical = resolved.name

        canonical_by_original[entity.name] = canonical
        key_by_canonical[canonical] = entity_key(
            canonical,
            entity.type,
            tenant_id,
            department_id,
        )

    resolved_entities = [entry[0] for entry in clusters]
    return resolved_entities, canonical_by_original, key_by_canonical


def remap_relationships(
    relationships: list[RelationshipOut],
    canonical_by_original: dict[str, str],
) -> list[RelationshipOut]:
    """Point every edge at the surviving canonical entity name."""

    mapped = []

    for relation in relationships:
        source = canonical_by_original.get(relation.source, relation.source)
        target = canonical_by_original.get(relation.target, relation.target)

        if source == target:
            continue

        mapped.append(RelationshipOut(
            source=source,
            target=target,
            type=relation.type,
            weight=relation.weight,
        ))

    return mapped


def resolve_extraction(
    extraction: ExtractionResult,
    embedder: Embedder,
    *,
    tenant_id: int,
    department_id: int,
) -> tuple[list[ResolvedEntity], list[RelationshipOut], dict[str, str]]:
    """Convenience wrapper used by the FastAPI batch endpoint."""

    entities, aliases, keys = resolve_entities(
        extraction,
        embedder,
        tenant_id=tenant_id,
        department_id=department_id,
    )
    return entities, remap_relationships(extraction.relationships, aliases), keys


def as_payload(
    entities: list[ResolvedEntity],
    relationships: list[RelationshipOut],
    keys: dict[str, str],
) -> dict[str, Any]:
    """JSON-safe payload for the graph upsert endpoint."""

    return {
        "entities": [
            {
                "name": entity.name,
                "type": entity.type,
                "description": entity.description,
                "aliases": entity.aliases,
                "node_key": keys[entity.name],
                "score": entity.score,
            }
            for entity in entities
        ],
        "relationships": [
            {
                "source": relation.source,
                "target": relation.target,
                "type": relation.type,
                "weight": relation.weight,
            }
            for relation in relationships
        ],
    }
