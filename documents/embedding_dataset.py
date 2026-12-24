"""Subtask 1 (DKH-12): build a tenant's embedding training dataset.

The dataset mixes two sources, always scoped to one organization:

* **Synthetic question-chunk pairs** generated from the tenant's active
  document chunks with the organization's LLM.
* **Feedback pairs** mined from `AnswerFeedback`/`ChatAnswer`: positive
  verdicts turn the cited chunks into positives; negative verdicts turn
  the cited chunks into hard negatives for the same question.

Hard negatives are also mined with the current embedding model (top
similar chunks that are not the positive), so
`MultipleNegativesRankingLoss` learns to separate near misses. Output is
standard JSONL (`train.jsonl`, `val.jsonl`) plus `manifest.json` stored
under a versioned object-storage prefix.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from dataclasses import dataclass

from django.conf import settings
from django.utils import timezone

from api.models import AnswerFeedback
from api.services import AIServiceError, ai_service_post

from .models import DocumentChunk
from .object_storage import put_text
from .versioning import ARCHIVED_STATUS


class DatasetBuildError(ValueError):
    """The tenant does not have enough usable data to train an adapter."""


_WHITESPACE = re.compile(r"\s+")
_LINE_PREFIX = re.compile(r"^\s*(?:[-*•]+|\d+[\.\)\-:]?)\s*")
_QUOTES = re.compile(r"^[\"'«»“”]+|[\"'«»“”]+$")


def _clean(value) -> str:
    return _WHITESPACE.sub(" ", str(value or "")).strip()


def _normalize_question(value: str) -> str:
    return _clean(value).casefold()


def _parse_questions(raw: str, limit: int) -> list[str]:
    questions = []
    seen = set()

    for line in (raw or "").splitlines():
        candidate = _LINE_PREFIX.sub("", line.strip())
        candidate = _QUOTES.sub("", candidate).strip()
        if len(candidate) < 8 or len(candidate) > 400:
            continue
        key = candidate.casefold()
        if key in seen:
            continue
        seen.add(key)
        questions.append(candidate)
        if len(questions) >= limit:
            break

    return questions


def _fallback_questions(content: str, count: int) -> list[str]:
    """Deterministic questions when the LLM is unavailable or too slow."""

    text = _clean(content)
    snippet = text[:70].rstrip(" .،,;:")
    if not snippet:
        return []

    questions = [f"بر اساس سند، {snippet} چه معنایی دارد؟"]
    if count > 1:
        questions.append(f"توضیح سند درباره «{snippet}» چیست؟")
    if count > 2:
        questions.append(f"سند در مورد {snippet} چه می‌گوید؟")
    return questions[:count]


def _llm_questions(content: str, count: int) -> list[str]:
    prompt = (
        "You are building a search-training dataset from an organization's "
        "documents. Read the passage and write "
        f"{count} short, natural questions in Persian that a user would ask "
        "and that can be answered ONLY from this passage. Return one "
        "question per line, no numbering, no explanations.\n\n"
        f"Passage:\n{content[:4000]}"
    )
    response = ai_service_post(
        "/api/llm/",
        json={"prompt": prompt, "max_tokens": 256, "temperature": 0.2},
        read_timeout=getattr(settings, "AI_SERVICE_LLM_READ_TIMEOUT", 600),
    )
    answer = response.json().get("answer", "")
    return _parse_questions(answer, count)


def generate_questions_for_chunk(content: str, count: int, generator=None) -> list[str]:
    """Return bounded questions for one chunk, never raising on LLM failure."""

    count = max(1, int(count))
    if generator is not None:
        try:
            raw = generator(content, count)
            if isinstance(raw, str):
                parsed = _parse_questions(raw, count)
            else:
                parsed = []
                for item in raw or []:
                    parsed.extend(_parse_questions(str(item), count))
                parsed = parsed[:count]
            if parsed:
                return parsed
        except Exception:
            pass
    else:
        try:
            parsed = _llm_questions(content, count)
            if parsed:
                return parsed
        except (AIServiceError, Exception):
            pass
    return _fallback_questions(content, count)


def _embed_texts_base(texts: list[str]) -> list[list[float]]:
    response = ai_service_post(
        "/api/embed/",
        json={"texts": texts},
        read_timeout=getattr(settings, "AI_SERVICE_READ_TIMEOUT", 120),
    )
    data = response.json()
    embeddings = data.get("embeddings") or []
    if len(embeddings) != len(texts):
        raise ValueError("Embedding count does not match dataset text count.")
    return embeddings


def _cosine(left, right) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)


def _chunk_queryset(tenant_id: int):
    return (
        DocumentChunk.objects
        .filter(
            document__tenant_id=tenant_id,
            is_active=True,
        )
        .exclude(document__status=ARCHIVED_STATUS)
        .select_related("document")
        .order_by("id")
    )


def _feedback_rows(tenant_id: int, chunks_by_id: dict, stats: dict):
    """Extract positive pairs and explicit hard negatives from feedback."""

    feedbacks = list(
        AnswerFeedback.objects
        .filter(tenant_id=tenant_id, answer__is_complete=True)
        .select_related("answer")
        .order_by("id")
    )

    parsed = []
    cited_ids = set()

    for feedback in feedbacks:
        answer = feedback.answer
        question = _clean(answer.question)
        if len(question) < 3:
            continue
        citations = answer.citations if isinstance(answer.citations, list) else []
        answer_cited_ids = []
        for item in citations:
            if not isinstance(item, dict):
                continue
            chunk_id = item.get("chunk_id")
            if isinstance(chunk_id, int):
                answer_cited_ids.append(chunk_id)
                cited_ids.add(chunk_id)
        parsed.append((feedback, question, answer_cited_ids))

    # Feedback may cite chunks beyond the capped synthetic window; resolve
    # them too, still tenant-scoped and active-only.
    missing = cited_ids - set(chunks_by_id)
    if missing:
        for chunk in _chunk_queryset(tenant_id).filter(id__in=missing):
            chunks_by_id[chunk.id] = chunk

    positives = []
    explicit_negatives: dict[str, list[str]] = {}
    negative_chunk_ids_by_question: dict[str, list[int]] = {}

    for feedback, question, answer_cited_ids in parsed:
        key = _normalize_question(question)
        valid_ids = [
            chunk_id for chunk_id in answer_cited_ids
            if chunk_id in chunks_by_id
        ]

        if feedback.is_positive:
            stats["feedback_positive"] += 1
            seen_ids = set()
            for chunk_id in valid_ids:
                if chunk_id in seen_ids:
                    continue
                seen_ids.add(chunk_id)
                chunk = chunks_by_id[chunk_id]
                positives.append(
                    {
                        "anchor": question,
                        "positive": _clean(chunk.content),
                        "negatives": [],
                        "source": "feedback_positive",
                        "chunk_id": chunk.id,
                        "department_id": chunk.document.department_id,
                    }
                )
                if len(seen_ids) >= 3:
                    break
        else:
            stats["feedback_negative"] += 1
            if valid_ids:
                bucket = negative_chunk_ids_by_question.setdefault(key, [])
                for chunk_id in valid_ids:
                    if chunk_id not in bucket:
                        bucket.append(chunk_id)

    for key, chunk_ids in negative_chunk_ids_by_question.items():
        texts = []
        for chunk_id in chunk_ids[:3]:
            text = _clean(chunks_by_id[chunk_id].content)
            if text and text not in texts:
                texts.append(text)
        explicit_negatives[key] = texts
        stats["feedback_negative_chunks"] += len(texts)

    # Attach explicit negatives to positive feedback rows of the same question.
    for row in positives:
        key = _normalize_question(row["anchor"])
        negatives = explicit_negatives.get(key, [])
        row["negatives"] = [text for text in negatives if text != row["positive"]][:3]
        if row["negatives"]:
            stats["explicit_hard_negative_rows"] += 1

    return positives, explicit_negatives, stats


def _mine_hard_negatives(
    rows: list[dict],
    chunks: list,
    max_negatives: int,
    embedder,
    stats: dict,
):
    """Attach top-similar non-positive chunks as hard negatives."""

    if max_negatives <= 0 or not rows or len(chunks) <= 1:
        return rows

    pool = chunks[: max(2, int(getattr(settings, "EMBEDDING_HARD_NEGATIVE_POOL", 80)))]
    try:
        chunk_vectors = embedder([_clean(chunk.content) for chunk in pool])
        anchor_vectors = embedder([row["anchor"] for row in rows])
        stats["hard_negative_mining"] = "embedding"
    except Exception:
        stats["hard_negative_mining"] = "fallback"
        chunk_vectors = None
        anchor_vectors = None

    chunk_ids = [chunk.id for chunk in pool]
    chunk_texts = [_clean(chunk.content) for chunk in pool]

    for index, row in enumerate(rows):
        existing = list(row.get("negatives") or [])
        if len(existing) >= max_negatives:
            row["negatives"] = existing[:max_negatives]
            continue

        candidates = []
        if chunk_vectors is not None and anchor_vectors is not None:
            anchor_vector = anchor_vectors[index]
            scored = []
            for position, chunk_id in enumerate(chunk_ids):
                if chunk_id == row.get("chunk_id"):
                    continue
                text = chunk_texts[position]
                if not text or text == row["positive"] or text in existing:
                    continue
                scored.append((_cosine(anchor_vector, chunk_vectors[position]), text))
            scored.sort(key=lambda item: item[0], reverse=True)
            candidates = [text for _, text in scored]
        else:
            for position, chunk_id in enumerate(chunk_ids):
                if chunk_id == row.get("chunk_id"):
                    continue
                text = chunk_texts[position]
                if not text or text == row["positive"] or text in existing:
                    continue
                candidates.append(text)

        for text in candidates:
            if len(existing) >= max_negatives:
                break
            if text not in existing:
                existing.append(text)

        row["negatives"] = existing[:max_negatives]
        if row["negatives"]:
            stats["rows_with_hard_negatives"] += 1

    return rows


def build_training_dataset(
    tenant_id: int,
    *,
    version: int = 1,
    max_chunks: int | None = None,
    questions_per_chunk: int | None = None,
    max_hard_negatives: int | None = None,
    min_pairs: int | None = None,
    generator=None,
    embedder=None,
) -> tuple[list[dict], dict]:
    """Build validated training rows for one tenant.

    Raises `DatasetBuildError` when the tenant has fewer usable pairs than
    the configured minimum; a bad row never aborts the whole build.
    """

    tenant_id = int(tenant_id)
    max_chunks = int(
        max_chunks if max_chunks is not None
        else getattr(settings, "EMBEDDING_DATASET_MAX_CHUNKS", 200)
    )
    questions_per_chunk = int(
        questions_per_chunk if questions_per_chunk is not None
        else getattr(settings, "EMBEDDING_QUESTIONS_PER_CHUNK", 2)
    )
    max_hard_negatives = int(
        max_hard_negatives if max_hard_negatives is not None
        else getattr(settings, "EMBEDDING_HARD_NEGATIVES", 2)
    )
    min_pairs = int(
        min_pairs if min_pairs is not None
        else getattr(settings, "EMBEDDING_MIN_DATASET_PAIRS", 4)
    )

    stats = {
        "chunks_considered": 0,
        "synthetic_pairs": 0,
        "feedback_positive": 0,
        "feedback_negative": 0,
        "feedback_negative_chunks": 0,
        "explicit_hard_negative_rows": 0,
        "rows_with_hard_negatives": 0,
        "hard_negative_mining": "none",
        "fallback_questions": 0,
    }

    all_chunks = list(_chunk_queryset(tenant_id)[: max(1, max_chunks)])
    stats["chunks_considered"] = len(all_chunks)

    if not all_chunks:
        raise DatasetBuildError(
            "The organization has no indexed document chunks to build a dataset."
        )

    chunks_by_id = {chunk.id: chunk for chunk in all_chunks}

    feedback_rows, explicit_negatives, stats = _feedback_rows(
        tenant_id,
        chunks_by_id,
        stats,
    )

    rows = []

    for chunk in all_chunks:
        content = _clean(chunk.content)
        if len(content) < 20:
            continue
        questions = generate_questions_for_chunk(
            content,
            questions_per_chunk,
            generator=generator,
        )
        if generator is None and questions == _fallback_questions(content, questions_per_chunk):
            stats["fallback_questions"] += 1
        for question in questions:
            rows.append(
                {
                    "anchor": question,
                    "positive": content,
                    "negatives": [],
                    "source": "synthetic",
                    "chunk_id": chunk.id,
                    "department_id": chunk.document.department_id,
                }
            )
            stats["synthetic_pairs"] += 1

    # Filter feedback rows to chunks that really belong to this tenant.
    for row in feedback_rows:
        if row["chunk_id"] in chunks_by_id:
            rows.append(row)

    if not rows:
        raise DatasetBuildError(
            "No usable training pairs could be built for this organization."
        )

    # De-duplicate identical (anchor, positive) pairs.
    deduped = []
    seen = set()
    for row in rows:
        key = (row["anchor"].casefold(), row["positive"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    rows = deduped

    embed = embedder or _embed_texts_base
    rows = _mine_hard_negatives(
        rows,
        all_chunks,
        max_hard_negatives,
        embed,
        stats,
    )

    stats["total_pairs"] = len(rows)
    stats["rows_with_negatives"] = sum(1 for row in rows if row.get("negatives"))

    if len(rows) < min_pairs:
        raise DatasetBuildError(
            f"Only {len(rows)} training pairs were built; at least {min_pairs} are required."
        )

    return rows, stats


def split_rows(rows: list[dict], tenant_id: int, version: int) -> tuple[list[dict], list[dict]]:
    """Deterministic train/validation split (keeps tiny datasets in train)."""

    seed = hashlib.sha256(f"{tenant_id}:{version}".encode()).hexdigest()[:16]
    shuffled = list(rows)
    random.Random(seed).shuffle(shuffled)

    if len(shuffled) < 5:
        return shuffled, []

    val_count = max(1, int(len(shuffled) * 0.1))
    return shuffled[val_count:], shuffled[:val_count]


def rows_to_jsonl(rows: list[dict]) -> str:
    return "\n".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        for row in rows
    ) + ("\n" if rows else "")


def dataset_prefix(tenant_id: int, version: int) -> str:
    return f"tenants/{int(tenant_id)}/datasets/v{int(version)}"


def store_dataset(
    tenant_id: int,
    version: int,
    rows: list[dict],
    stats: dict,
) -> dict:
    """Write train/val JSONL and a manifest to versioned object storage."""

    train_rows, val_rows = split_rows(rows, tenant_id, version)
    train_text = rows_to_jsonl(train_rows)
    val_text = rows_to_jsonl(val_rows)

    prefix = dataset_prefix(tenant_id, version)
    digest = hashlib.sha256(
        (train_text + "\n--VAL--\n" + val_text).encode("utf-8")
    ).hexdigest()

    manifest = {
        "format": "rag-embedding-dataset-v1",
        "tenant_id": int(tenant_id),
        "version": int(version),
        "created_at": timezone.now().isoformat(),
        "counts": {
            "total": len(rows),
            "train": len(train_rows),
            "val": len(val_rows),
        },
        "stats": stats,
        "dataset_sha256": digest,
    }

    put_text(f"{prefix}/train.jsonl", train_text)
    put_text(f"{prefix}/val.jsonl", val_text)
    put_text(
        f"{prefix}/manifest.json",
        json.dumps(manifest, ensure_ascii=False, indent=2),
    )

    return {
        "dataset_key": prefix,
        "dataset_sha256": digest,
        "counts": manifest["counts"],
        "manifest": manifest,
    }
