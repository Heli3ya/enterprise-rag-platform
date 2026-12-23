"""Subtask 2 — tenant-scoped Domain Glossary query expansion (DKH-11).

Runs inside the FastAPI inference service before retrieval and before the
LLM call. Two things make it safe for an enterprise deployment:

1. **Strict scope.** Glossary rows are loaded from PostgreSQL with
   ``tenant_id = %s AND (department_id IS NULL OR department_id = %s)``.
   The tenant id always comes from the authenticated Django caller, never
   from the request body's free-form fields. Another organization's
   abbreviations cannot enter the cache, the expanded query, or the
   prompt.
2. **Redis caching with tenant-versioned keys.** Both the glossary table
   snapshot and the expanded query are cached in Redis under a per-tenant
   version counter. Any glossary write in Django bumps that counter via
   ``POST /api/glossary/invalidate/``, so all cached expansions for that
   tenant become stale at once — while other tenants keep their caches.

The expansion is fully deterministic (no LLM round trip) and bounded so
it adds microseconds, not seconds, to a question.
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from db import get_db_connection, release_db_connection
from entity_resolution import normalize_persian


CACHE_TTL_SECONDS = int(os.getenv("AI_GLOSSARY_CACHE_SECONDS", "300"))
MAX_MATCHED_TERMS = int(os.getenv("AI_GLOSSARY_MAX_TERMS", "5"))
MAX_ADDITIONS = 6
MAX_SYNONYMS_PER_TERM = 3
MAX_DEFINITION_CHARS = 500
MAX_EXPANDED_QUERY_CHARS = 1000
MAX_PROMPT_GLOSSARY_CHARS = 2500

_redis_client = None


def get_redis_client():
    """Return a lazily created Redis client, or None if unavailable."""

    global _redis_client

    if _redis_client is not None:
        return _redis_client

    try:
        import redis
    except ImportError:
        return None

    url = os.getenv("REDIS_CACHE_URL", "redis://127.0.0.1:6379/1")
    try:
        _redis_client = redis.Redis.from_url(
            url,
            socket_connect_timeout=1,
            socket_timeout=2,
            decode_responses=True,
        )
        _redis_client.ping()
    except Exception:
        # Redis is a speed optimisation, never a correctness requirement.
        _redis_client = None

    return _redis_client


def _cache_get(client, key):
    if client is None:
        return None
    try:
        raw = client.get(key)
        return json.loads(raw) if raw is not None else None
    except Exception:
        return None


def _cache_set(client, key, value, ttl=CACHE_TTL_SECONDS):
    if client is None:
        return
    try:
        client.setex(key, max(1, int(ttl)), json.dumps(value, ensure_ascii=False))
    except Exception:
        pass


def cache_version(tenant_id: int, client=None) -> int:
    """Read the tenant's glossary cache generation."""

    client = client if client is not None else get_redis_client()
    if client is None:
        return 0
    try:
        raw = client.get(f"glossary:version:{int(tenant_id)}")
        return int(raw) if raw is not None else 0
    except Exception:
        return 0


def invalidate_tenant_glossary(tenant_id: int) -> dict:
    """Bump the tenant's version counter so cached expansions expire."""

    client = get_redis_client()
    if client is None:
        return {"invalidated": False, "tenant_id": int(tenant_id), "version": 0}

    try:
        version = int(client.incr(f"glossary:version:{int(tenant_id)}"))
        return {"invalidated": True, "tenant_id": int(tenant_id), "version": version}
    except Exception:
        return {"invalidated": False, "tenant_id": int(tenant_id), "version": 0}


def _safe_normalize(value) -> str:
    if not isinstance(value, str):
        return ""
    try:
        text = normalize_persian(value)
    except ValueError:
        return ""
    # Underscores are word characters, so a query typed as "مدیریت_پروژه"
    # would otherwise never match the phrase "مدیریت پروژه". Treat them as
    # separators before applying phrase boundary matching.
    return " ".join(text.replace("_", " ").split())


def _contains_phrase(normalized_text: str, phrase: str) -> bool:
    """Word-boundary phrase match over normalized Persian/English text."""

    if not normalized_text or not phrase:
        return False

    pattern = r"(?<!\w)" + re.escape(phrase) + r"(?!\w)"
    return re.search(pattern, normalized_text, flags=re.IGNORECASE) is not None


def load_glossary_entries(
    tenant_id: int,
    department_id: int | None,
    *,
    client=None,
):
    """Load all glossary rows visible to `(tenant_id, department_id)`.

    Department NULL means organization-wide, so it applies to every
    department of that tenant; a department-specific row applies only to
    its own department. No row from another tenant can ever be returned.
    """

    client = client if client is not None else get_redis_client()
    version = cache_version(tenant_id, client=client)
    scope = str(int(department_id)) if department_id else "org"
    key = f"glossary:entries:{int(tenant_id)}:{version}:{scope}"

    cached = _cache_get(client, key)
    if cached is not None:
        return cached

    connection = None
    try:
        connection = get_db_connection()
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT term, synonyms, definition, department_id
                FROM api_domainglossary
                WHERE tenant_id = %s
                  AND (department_id IS NULL OR department_id = %s)
                ORDER BY (department_id IS NULL) DESC, id ASC
                """,
                (int(tenant_id), int(department_id) if department_id else -1),
            )
            rows = cursor.fetchall()

        entries = []
        for term, synonyms, definition, entry_department_id in rows:
            if isinstance(synonyms, str):
                try:
                    synonyms = json.loads(synonyms)
                except ValueError:
                    synonyms = []
            if not isinstance(synonyms, list):
                synonyms = []

            entries.append(
                {
                    "term": term or "",
                    "synonyms": [str(item) for item in synonyms if item],
                    "definition": definition or "",
                    "department_id": entry_department_id,
                }
            )

        _cache_set(client, key, entries)
        return entries
    except Exception as exc:
        # A glossary outage must not take down search: return no expansion
        # and let the ordinary hybrid pipeline answer the question.
        print(f"[ai_service] glossary load fallback: {exc}", flush=True)
        return []
    finally:
        release_db_connection(connection)


def _compute_expansion(query: str, tenant_id: int, department_id: int | None, entries: list[dict]):
    """Pure, deterministic expansion over a scoped glossary snapshot."""

    original = (query or "").strip()
    normalized_query = _safe_normalize(original)
    additions = []
    seen_additions = {normalized_query}

    matched_terms = []
    definitions = []

    def add(phrase: str):
        phrase = phrase.strip()
        key = _safe_normalize(phrase)
        if not phrase or not key or key in seen_additions:
            return
        seen_additions.add(key)
        additions.append(phrase)

    for entry in entries:
        if len(matched_terms) >= MAX_MATCHED_TERMS:
            break

        term = entry.get("term") or ""
        normalized_term = _safe_normalize(term)
        synonyms = entry.get("synonyms") or []
        definition = (entry.get("definition") or "").strip()

        matched_synonym = None
        for synonym in synonyms:
            normalized_synonym = _safe_normalize(synonym)
            if normalized_synonym and _contains_phrase(
                normalized_query, normalized_synonym
            ):
                matched_synonym = synonym
                break

        term_in_query = _contains_phrase(normalized_query, normalized_term)

        if not matched_synonym and not term_in_query:
            continue

        # Abbreviation -> canonical phrase. The canonical phrase is what
        # the organization's documents spell out, so appending it lifts
        # both the semantic embedding and the cross-encoder score of the
        # document containing the full term.
        if matched_synonym and not term_in_query:
            add(term)

        # Canonical phrase -> known abbreviations (helps documents that
        # themselves use the short code).
        if term_in_query:
            for synonym in synonyms[:MAX_SYNONYMS_PER_TERM]:
                add(synonym)

        matched_terms.append(
            {
                "term": term,
                "matched_synonym": matched_synonym,
                "definition": definition,
                "department_id": entry.get("department_id"),
            }
        )

        if definition:
            text = definition[:MAX_DEFINITION_CHARS]
            definitions.append(
                f"{term}: {text}" if term else text
            )

    expanded = original
    for phrase in additions[:MAX_ADDITIONS]:
        candidate = f"{expanded} {phrase}"
        if len(candidate) > MAX_EXPANDED_QUERY_CHARS:
            break
        expanded = candidate

    return {
        "original_query": original,
        "expanded_query": expanded,
        "expansion_terms": additions[:MAX_ADDITIONS],
        "matched_terms": matched_terms,
        "definitions": definitions,
        "applied": bool(matched_terms),
    }


def expand_query(
    query: str,
    tenant_id: int,
    department_id: int | None,
    *,
    client=None,
):
    """Expand one user query using only the caller's tenant glossary."""

    client = client if client is not None else get_redis_client()
    version = cache_version(tenant_id, client=client)
    scope = str(int(department_id)) if department_id else "org"
    digest = hashlib.sha256(_safe_normalize(query).encode("utf-8")).hexdigest()[:24]
    key = f"glossary:expand:{int(tenant_id)}:{version}:{scope}:{digest}"

    cached = _cache_get(client, key)
    if cached is not None:
        return cached

    entries = load_glossary_entries(tenant_id, department_id, client=client)
    result = _compute_expansion(query, tenant_id, department_id, entries)
    _cache_set(client, key, result)
    return result


def inject_glossary_into_prompt(prompt: str, definitions: list[str] | None) -> str:
    """Inject organization definitions into the System Prompt before LLM.

    When the list is empty the prompt is returned byte-for-byte unchanged,
    so the evaluation prompt parity with the production prompt holds for
    every question that did not trigger a glossary match.
    """

    header = (
        "Organization domain glossary (approved terminology; use these "
        "definitions to interpret the question and the document context, "
        "but never invent facts beyond the provided document context):"
    )
    budget = MAX_PROMPT_GLOSSARY_CHARS - len(header) - 2
    cleaned = []
    total = 0

    for item in definitions or []:
        if not isinstance(item, str):
            continue
        text = " ".join(item.split()).strip()
        if not text:
            continue
        text = text[:MAX_DEFINITION_CHARS]
        if total + len(text) + 2 > budget:
            break
        cleaned.append(text)
        total += len(text) + 2

    if not cleaned:
        return prompt

    block = header + "\n" + "\n".join(f"- {item}" for item in cleaned)

    marker = "User question:"
    if marker in prompt:
        return prompt.replace(marker, f"{block}\n\n{marker}", 1)

    return f"{block}\n\n{prompt}"
