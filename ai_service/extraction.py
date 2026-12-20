"""
Structured entity/relationship extraction for Persian and English chunks.

The LLM is treated as an untrusted producer: its output is parsed
defensively and validated against a strict JSON Schema before anything
reaches the graph. Validation uses stdlib dataclasses so this module stays
importable without the inference stack. One call handles a whole batch so a
document with many chunks does not pay one LLM round-trip per chunk.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable


ENTITY_TYPES = (
    "Contract",
    "Amendment",
    "LegalClause",
    "Person",
    "Equipment",
    "Department",
    "Organization",
    "Date",
    "Amount",
)

RELATIONSHIP_TYPES = ("MENTIONS", "RELATED_TO", "BELONGS_TO")

EXTRACTION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["entities", "relationships"],
    "additionalProperties": False,
    "properties": {
        "entities": {
            "type": "array",
            "maxItems": 60,
            "items": {
                "type": "object",
                "required": ["name", "type", "description"],
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 200},
                    "type": {"enum": list(ENTITY_TYPES)},
                    "description": {"type": "string", "maxLength": 500},
                },
            },
        },
        "relationships": {
            "type": "array",
            "maxItems": 120,
            "items": {
                "type": "object",
                "required": ["source", "target", "type", "weight"],
                "additionalProperties": False,
                "properties": {
                    "source": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "minLength": 1},
                    "type": {"enum": list(RELATIONSHIP_TYPES)},
                    "weight": {"type": "number", "minimum": 0, "maximum": 1},
                },
            },
        },
    },
}

EXTRACTION_SYSTEM_PROMPT = f"""You are an information-extraction engine for enterprise documents written in Persian or English.
Return ONLY one JSON object that matches this JSON Schema exactly:

{json.dumps(EXTRACTION_JSON_SCHEMA, ensure_ascii=False)}

Rules:
- Extract only facts present in the supplied chunks. Never invent a name, date, clause or amount.
- Keep each entity name exactly as written in the text. Do not translate and do not re-spell it; normalisation is done by deterministic code afterwards.
- Both Persian and English text are valid. A Persian name and its English spelling are two mentions of one entity only when the text says so.
- Every relationship source and target must be a name that appears in `entities`.
- Use `weight` between 0 and 1 to express how strongly the two entities are connected in the text.
- If there is nothing to extract, return {{"entities": [], "relationships": []}}.
- No prose, no Markdown fence, no comments. The first character of your answer must be {{.
"""


@dataclass
class EntityOut:
    name: str
    type: str
    description: str = ""


@dataclass
class RelationshipOut:
    source: str
    target: str
    type: str
    weight: float


@dataclass
class ExtractionResult:
    entities: list[EntityOut] = field(default_factory=list)
    relationships: list[RelationshipOut] = field(default_factory=list)


def _text(value: Any, label: str, maximum: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value.strip()[:maximum]


def _validate_extraction(data: Any) -> ExtractionResult:
    """Hand-rolled validation keeps this module importable with stdlib only."""

    if not isinstance(data, dict):
        raise ValueError("extraction response is not a JSON object")

    raw_entities = data.get("entities", [])
    raw_relations = data.get("relationships", [])

    if not isinstance(raw_entities, list) or not isinstance(raw_relations, list):
        raise ValueError("entities and relationships must be arrays")
    if len(raw_entities) > 60 or len(raw_relations) > 120:
        raise ValueError("extraction response exceeds the batch caps")

    entities = []

    for item in raw_entities:
        if not isinstance(item, dict):
            raise ValueError("entity rows must be objects")
        name = _text(item.get("name"), "entity name")
        kind = item.get("type")
        if kind not in ENTITY_TYPES:
            raise ValueError(f"unsupported entity type: {kind}")
        description = item.get("description", "")
        if not isinstance(description, str):
            raise ValueError("entity description must be a string")
        entities.append(EntityOut(name=name, type=kind, description=description[:500]))

    names = {entity.name for entity in entities}
    relationships = []

    for item in raw_relations:
        if not isinstance(item, dict):
            raise ValueError("relationship rows must be objects")
        source = _text(item.get("source"), "relationship source")
        target = _text(item.get("target"), "relationship target")
        if source not in names or target not in names:
            raise ValueError("relationship endpoints must be listed entities")
        kind = item.get("type")
        if kind not in RELATIONSHIP_TYPES:
            raise ValueError(f"unsupported relationship type: {kind}")
        weight = item.get("weight")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 <= weight <= 1:
            raise ValueError("relationship weight must be between 0 and 1")
        relationships.append(RelationshipOut(source=source, target=target, type=kind, weight=float(weight)))

    return ExtractionResult(entities=entities, relationships=relationships)


def build_extraction_prompt(chunks: list[dict[str, Any]]) -> str:
    """Build one user message carrying every chunk of the batch."""

    blocks = []
    for chunk in chunks:
        blocks.append(
            f"[chunk_id={chunk['chunk_id']} document_id={chunk['document_id']}]\n"
            f"{chunk['text']}"
        )

    return (
        EXTRACTION_SYSTEM_PROMPT
        + "\n\n--- TEXT TO PROCESS ---\n"
        + "\n\n".join(blocks)
        + "\n\n--- END OF TEXT ---\n"
    )


def parse_extraction_response(payload: str) -> ExtractionResult:
    """Parse and validate an LLM answer, tolerating fences and preambles."""

    if not isinstance(payload, str) or not payload.strip():
        raise ValueError("empty extraction response")

    text = payload.strip()

    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in extraction response")

    data, _end = json.JSONDecoder().raw_decode(text[start:])

    if not isinstance(data, dict):
        raise ValueError("extraction response is not a JSON object")

    return _validate_extraction(data)


GenerateFn = Callable[..., str]


def extract_batch(
    chunks: list[dict[str, Any]],
    generate: GenerateFn,
    *,
    timeout: float | None = None,
) -> ExtractionResult:
    """One bounded LLM call for a whole batch of chunks."""

    if not chunks:
        return ExtractionResult()

    prompt = build_extraction_prompt(chunks)
    raw = generate(
        prompt,
        temperature=0,
        max_tokens=int(os.getenv("AI_GRAPH_EXTRACT_MAX_TOKENS", "1800")),
        timeout=timeout,
    )

    return parse_extraction_response(raw)
