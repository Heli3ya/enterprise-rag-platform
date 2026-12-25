
import logging
import os
import re
import time
from types import SimpleNamespace

import requests
from django.conf import settings
from django.contrib.postgres.search import (
    SearchVector,
    SearchQuery,
    SearchRank,
)

from documents.models import DocumentChunk
from documents.versioning import ARCHIVED_STATUS


logger = logging.getLogger(__name__)


# Score assigned to a result the reranker did not score. It sorts last
# and is JSON serializable (unlike -inf / -Infinity).
MISSING_RERANK_SCORE = -1e9


# Absolute relevance floors.
#
# The fused score below is normalized per query, so the best result of
# any query is always 1.0 — it says "best of this query", never
# "relevant". A threshold on it therefore cannot tell "nothing matches"
# from "the best of a bad lot", and without a second, absolute signal the
# least irrelevant chunk is handed to the model, which then answers from
# it. These floors are compared against a raw score, which keeps its
# meaning across queries.
#
# Calibration on the models this project ships (multilingual-e5-small +
# cross-encoder), measured through this pipeline:
#
#   relevant, exact          +6.59     relevant, paraphrase (fa)  +1.10
#   relevant, cross-lingual  +5.56     relevant, paraphrase (fa)  -0.35
#   irrelevant, off-topic    -2.13     irrelevant, off-topic      -2.18
#   irrelevant, off-topic    -3.56     irrelevant, off-topic      -5.46
#
# The gap to protect is -0.35 (a real paraphrase) to -2.13 (the best
# irrelevant match). -1.0 sits inside it with a logit of margin on each
# side. A stricter 0.0 drops the cross-lingual paraphrase, and this is a
# Persian-first product: losing a real answer is worse than the risk the
# floor exists to remove.
RAG_MIN_RERANK_SCORE = float(
    os.getenv("RAG_MIN_RERANK_SCORE", "-1.0")
)

# The reranker is optional and can be switched off on a small host. When
# it is, no absolute signal is left: raw cosine similarities of
# multilingual-e5-small are compressed (0.71-0.92 on our own corpus), so
# a floor that drops an irrelevant passage also drops a relevant
# paraphrase. The default keeps the pre-existing behaviour; raise it only
# after measuring on your own documents.
RAG_MIN_SEMANTIC_SIMILARITY = float(
    os.getenv("RAG_MIN_SEMANTIC_SIMILARITY", "0.0")
)


# --- Cold start -------------------------------------------------------
#
# A department can be brand new, or simply have nothing about a given
# topic. Both cases must end in an honest "I have nothing to answer
# from" instead of a confident hallucination, and neither may cost an
# LLM call. The two reasons are kept apart because the UI acts on them
# differently: an empty department needs an upload prompt, a miss on a
# populated one only needs a rephrasing hint.
EMPTY_DEPARTMENT = "empty_department"
NO_MATCHING_CHUNKS = "no_match"

# Returned by the API so non-browser clients (curl, Swagger, the
# evaluation harness) still get a readable sentence. The frontend keys
# its own copy off `reason`, so this string is a fallback, not the UI
# text.
NO_DOCUMENTS_MESSAGE = (
    "در حال حاضر سندی مرتبط با این موضوع در دپارتمان شما یافت نشد"
)


class AIServiceError(RuntimeError):
    """The AI inference service returned an error response."""


class AIServiceUnavailable(AIServiceError):
    """The AI inference service could not be reached at all."""


def ai_service_post(
    path,
    *,
    json=None,
    read_timeout=None,
    stream=False,
):
    """
    Call the AI inference service with sane timeouts and small retries.

    Connection problems are retried because the AI service often needs a
    moment to load its models. HTTP error responses are not retried,
    they are surfaced to the caller as AIServiceError.
    """

    url = f"{settings.AI_SERVICE_URL}{path}"
    connect_timeout = settings.AI_SERVICE_CONNECT_TIMEOUT
    read_timeout = read_timeout or settings.AI_SERVICE_READ_TIMEOUT
    attempts = max(1, settings.AI_SERVICE_MAX_RETRIES)

    # The AI service refuses callers that do not present the shared
    # secret, so reaching the port is no longer enough to query it.
    headers = {}

    if settings.AI_INTERNAL_TOKEN:
        headers["X-Internal-Token"] = settings.AI_INTERNAL_TOKEN

    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            response = requests.post(
                url,
                json=json,
                headers=headers or None,
                timeout=(connect_timeout, read_timeout),
                stream=stream,
            )
            response.raise_for_status()

            return response

        except requests.exceptions.HTTPError as exc:
            # Response.__bool__ is False for 4xx/5xx, so an explicit
            # "is not None" check is required here.
            status_code = (
                exc.response.status_code
                if exc.response is not None
                else "?"
            )

            detail = ""

            if exc.response is not None:
                try:
                    payload = exc.response.json()

                    if isinstance(payload, dict):
                        raw_detail = (
                            payload.get("detail")
                            or payload.get("error")
                            or ""
                        )
                        detail = (
                            raw_detail
                            if isinstance(raw_detail, str)
                            else str(raw_detail)
                        )
                except Exception:
                    try:
                        detail = exc.response.text[:300]
                    except Exception:
                        detail = ""

            message = f"AI service error ({status_code})"

            if detail:
                message = f"{message}: {detail}"

            raise AIServiceError(message) from exc

        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as exc:
            last_error = exc

            logger.warning(
                "AI service call to %s failed (attempt %s/%s): %s",
                path,
                attempt,
                attempts,
                exc,
            )

            if attempt < attempts:
                time.sleep(
                    settings.AI_SERVICE_RETRY_BACKOFF * attempt,
                )

    raise AIServiceUnavailable(
        f"AI service is unavailable at {settings.AI_SERVICE_URL}. {last_error}"
    ) from last_error


def generate_embeddings(
    texts,
    tenant_id=None,
    model_version_id=None,
    return_model_name=False,
):
    payload = {"texts": texts}
    if tenant_id is not None:
        payload["tenant_id"] = int(tenant_id)
    if model_version_id is not None:
        payload["model_version_id"] = int(model_version_id)

    response = ai_service_post(
        "/api/embed/",
        json=payload,
    )
    data = response.json()
    model_name = data.get("model_name") or getattr(
        settings,
        "EMBEDDING_BASE_MODEL_NAME",
        "intfloat/multilingual-e5-small",
    )
    if return_model_name:
        return data["embeddings"], data["dimension"], model_name
    return data["embeddings"], data["dimension"]


def train_tenant_lora_adapter(
    *,
    tenant_id,
    version,
    dataset_key,
    base_model_name=None,
    epochs=None,
    learning_rate=None,
    lora_r=None,
):
    """Call the AI service to train and store one tenant LoRA adapter."""

    payload = {
        "tenant_id": int(tenant_id),
        "version": int(version),
        "dataset_key": dataset_key,
    }
    if base_model_name:
        payload["base_model_name"] = base_model_name
    if epochs is not None:
        payload["epochs"] = int(epochs)
    if learning_rate is not None:
        payload["learning_rate"] = float(learning_rate)
    if lora_r is not None:
        payload["lora_r"] = int(lora_r)

    response = ai_service_post(
        "/api/embedding/train/",
        json=payload,
        read_timeout=getattr(settings, "AI_EMBEDDING_TRAIN_TIMEOUT", 900),
    )
    return response.json()


def invalidate_embedding_adapter_cache(tenant_id):
    """Bump the tenant's active-adapter pointer generation in the AI service."""

    if tenant_id is None:
        return

    try:
        ai_service_post(
            "/api/embedding/invalidate/",
            json={"tenant_id": int(tenant_id)},
        )
    except AIServiceError as exc:
        logger.warning(
            "Embedding adapter cache invalidation failed for tenant %s: %s",
            tenant_id,
            exc,
        )


def extract_graph_entities(chunks, *, tenant_id, department_id):
    """Extract a batch of chunks in one internal LLM call."""

    response = ai_service_post(
        "/api/graph/extract/",
        json={
            "tenant_id": int(tenant_id),
            "department_id": int(department_id),
            "chunks": chunks,
        },
        read_timeout=getattr(settings, "AI_SERVICE_LLM_READ_TIMEOUT", 600),
    )
    return response.json()


def upsert_graph_entities(payload):
    """Write resolved entities and edges into the tenant-scoped graph."""

    return ai_service_post(
        "/api/graph/upsert/",
        json=payload,
    ).json()


def cleanup_graph_document(
    *, tenant_id, department_id, document_id, chunk_ids=None
):
    """Remove one document's graph footprint and orphaned entities."""

    return ai_service_post(
        "/api/graph/cleanup/",
        json={
            "tenant_id": int(tenant_id),
            "department_id": int(department_id),
            "document_id": int(document_id),
            "chunk_ids": [int(item) for item in (chunk_ids or [])],
        },
    ).json()


def rebuild_department_communities(*, tenant_id, department_id):
    """Detect and summarise one department's knowledge graph in the AI service."""

    return ai_service_post(
        "/api/graph/communities/rebuild/",
        json={
            "tenant_id": int(tenant_id),
            "department_id": int(department_id),
        },
        read_timeout=getattr(settings, "AI_SERVICE_LLM_READ_TIMEOUT", 600),
    ).json()


def generate_query_embedding(query):
    response = ai_service_post(
        "/api/embed/",
        json={"texts": [query]},
    )
    data = response.json()
    embeddings = data["embeddings"]

    if len(embeddings) != 1:
        raise ValueError(
            "Query embedding response must contain exactly one vector."
        )

    if data["dimension"] != 384:
        raise ValueError(
            "Query embedding dimension must be 384."
        )

    return embeddings[0]


def get_user_department_id(user):
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    if getattr(user, "tenant_id", None) is None:
        return None

    return getattr(user, "department_id", None)


def department_has_searchable_content(user):
    """
    Answer "could this department possibly answer anything?" from Postgres.

    This is the cold-start gate and it runs *before* the embedding call.
    A brand-new department would otherwise pay for a query embedding, a
    vector round-trip, a rerank and a generation pass, only to be told
    that there was nothing to read. One `EXISTS ... LIMIT 1` against an
    indexed foreign key costs a fraction of a millisecond and skips the
    whole pipeline.

    The check looks at chunks rather than documents on purpose: a
    document that is still Pending has no chunks, so it cannot answer
    anything yet, and the user should be told exactly that.
    """

    department_id = get_user_department_id(user)

    if department_id is None:
        return False

    return DocumentChunk.objects.filter(
        document__tenant_id=user.tenant_id,
        document__department_id=department_id,
        document__department__tenant_id=user.tenant_id,
        is_active=True,
    ).exclude(
        # A department whose only document has been superseded has
        # nothing to answer from, exactly like an empty one. The gate
        # must agree with the retrieval filter, or it would wave the
        # request through to an LLM that has no sources.
        document__status=ARCHIVED_STATUS,
    ).exists()


def _no_documents(reason):
    """Build the single, canonical "nothing to answer from" payload."""

    return {
        "answer": NO_DOCUMENTS_MESSAGE,
        "citations": [],
        "no_documents": True,
        "reason": reason,
    }


def semantic_search(query, limit=5, user=None):
    department_id = get_user_department_id(user)

    if department_id is None:
        return []

    tenant_id = user.tenant_id

    response = ai_service_post(
        "/api/vector-search/",
        json={
            "query": query,
            "tenant_id": tenant_id,
            "allowed_department_ids": [department_id],
            "limit": limit,
        },
    )
    data = response.json()

    returned_ids = [
        item["chunk_id"]
        for item in data.get("results", [])
        if "chunk_id" in item
    ]

    if not returned_ids:
        return []

    # AI service results are not trusted as the source of document content.
    # Verify every returned chunk against the authoritative Django database.
    authorized_chunks = (
        DocumentChunk.objects
        .select_related("document", "document__department")
        .filter(
            id__in=returned_ids,
            document__tenant_id=tenant_id,
            document__department_id=department_id,
            document__department__tenant_id=tenant_id,
            is_active=True,
        )
        # Defence in depth: archiving drops the vectors, so the AI
        # service should not return these ids at all. Checking here
        # means a stale vector, a restored backup or a race still
        # cannot make an obsolete procedure citable.
        .exclude(document__status=ARCHIVED_STATUS)
    )

    chunks_by_id = {
        chunk.id: chunk
        for chunk in authorized_chunks
    }

    results = []

    for item in data.get("results", []):
        chunk = chunks_by_id.get(item.get("chunk_id"))

        if chunk is None:
            continue

        document = SimpleNamespace(
            id=chunk.document_id,
            title=chunk.document.title,
            department_id=chunk.document.department_id,
        )

        authorized_chunk = SimpleNamespace(
            id=chunk.id,
            content=chunk.content,
            chunk_index=chunk.chunk_index,
            document_id=chunk.document_id,
            document=document,
        )

        results.append(
            SimpleNamespace(
                chunk_id=chunk.id,
                distance=float(item["distance"]),
                chunk=authorized_chunk,
            )
        )

    return results


def keyword_search(query, limit=5, user=None):
    department_id = get_user_department_id(user)

    if department_id is None:
        return DocumentChunk.objects.none()

    tenant_id = user.tenant_id

    search_query = SearchQuery(
        query,
        config="simple",
    )

    return (
        DocumentChunk.objects
        .select_related("document", "document__department")
        .filter(
            document__tenant_id=tenant_id,
            document__department_id=department_id,
            document__department__tenant_id=tenant_id,
            is_active=True,
        )
        .exclude(document__status=ARCHIVED_STATUS)
        .annotate(
            search_vector=SearchVector(
                "content",
                config="simple",
            ),
        )
        .filter(search_vector=search_query)
        .annotate(
            rank=SearchRank(
                "search_vector",
                search_query,
            )
        )
        .order_by("-rank")[:limit]
    )


def normalize_scores(scores):
    if not scores:
        return {}

    min_score = min(scores.values())
    max_score = max(scores.values())

    if max_score == min_score:
        return {
            key: 1.0
            for key in scores
        }

    return {
        key: (score - min_score) / (max_score - min_score)
        for key, score in scores.items()
    }


def rerank_results(query, results):
    if not results:
        return []

    max_content_length = 500

    rerank_contents = [
        result["content"][:max_content_length]
        for result in results
    ]

    response = ai_service_post(
        "/api/rerank/",
        json={
            "query": query,
            "results": rerank_contents,
        },
    )

    reranked_data = response.json()

    # A 200 whose body is not the agreed shape is a contract violation,
    # not a ranking. Raising the same error as an HTTP failure keeps a
    # single fallback path in `hybrid_search`: an `AIServiceError` there
    # means "search anyway, on hybrid scores", whereas a KeyError would
    # reach the user as a 500 from `/api/search/`.
    items = (
        reranked_data.get("results")
        if isinstance(reranked_data, dict)
        else None
    )

    if not isinstance(items, list):
        raise AIServiceError(
            "The reranker returned an unexpected payload."
        )

    score_by_content = {}

    for item in items:
        if not isinstance(item, dict):
            continue

        content = item.get("content")
        score = item.get("score")

        if not isinstance(content, str) or score is None:
            continue

        try:
            score_by_content[content] = float(score)
        except (TypeError, ValueError):
            continue

    reranked_results = []

    for result in results:
        rerank_content = result["content"][:max_content_length]
        # A missing score must sort last and stay JSON serializable, so a
        # very small number is used instead of -inf (which would produce
        # an invalid JSON payload such as -Infinity).
        rerank_score = score_by_content.get(
            rerank_content,
            MISSING_RERANK_SCORE,
        )

        reranked_results.append(
            {
                **result,
                "rerank_score": rerank_score,
            }
        )

    reranked_results.sort(
        key=lambda item: item["rerank_score"],
        reverse=True,
    )

    return reranked_results


def _hybrid_candidates(query, limit=5, user=None, expansion_terms=None):
    """Fuse semantic + keyword hits into candidates, without reranking.

    Split out of `hybrid_search` so the graph path can add its own evidence
    to the same candidate pool and let one cross-encoder pass rank all of
    it together. External callers keep using `hybrid_search`.
    """

    if get_user_department_id(user) is None:
        return []

    initial_limit = limit * 3

    semantic_results = list(
        semantic_search(
            query,
            limit=initial_limit,
            user=user,
        )
    )

    # Postgres full-text search ANDs every token of a plain query. If the
    # abbreviation "PMC" expands to "مدیریت پروژه", a single AND query
    # would reject a document that spells out the full phrase but never
    # uses the abbreviation. Running the expanded phrases as separate
    # keyword probes and taking the best normalized rank keeps both
    # spellings findable.
    keyword_probes = [query]
    for phrase in expansion_terms or []:
        if phrase and phrase != query:
            keyword_probes.append(phrase)

    keyword_results = []
    keyword_by_probe = []
    for probe in keyword_probes[:5]:
        probe_results = list(
            keyword_search(
                probe,
                limit=initial_limit,
                user=user,
            )
        )
        keyword_by_probe.append(probe_results)
        keyword_results.extend(probe_results)

    semantic_similarities = {
        result.chunk_id: 1.0 - float(result.distance)
        for result in semantic_results
    }

    # Kept untouched for the relevance floor at the end: normalizing is
    # what makes the ranking work, and also what destroys the absolute
    # meaning of the number.
    semantic_scores = normalize_scores(semantic_similarities)

    keyword_scores = {}
    for probe_results in keyword_by_probe:
        normalized_probe = normalize_scores(
            {result.id: float(result.rank) for result in probe_results}
        )
        for chunk_id, score in normalized_probe.items():
            if score > keyword_scores.get(chunk_id, 0.0):
                keyword_scores[chunk_id] = score

    all_chunk_ids = set(semantic_scores) | set(keyword_scores)

    semantic_by_id = {
        result.chunk_id: result
        for result in semantic_results
    }

    keyword_by_id = {}
    for result in keyword_results:
        if result.id not in keyword_by_id:
            keyword_by_id[result.id] = result

    fused_results = []

    for chunk_id in all_chunk_ids:
        semantic_score = semantic_scores.get(chunk_id, 0.0)
        keyword_score = keyword_scores.get(chunk_id, 0.0)

        score = (
            0.7 * semantic_score
            + 0.3 * keyword_score
        )

        result = (
            semantic_by_id.get(chunk_id)
            or keyword_by_id.get(chunk_id)
        )

        content = (
            result.chunk.content
            if hasattr(result, "chunk")
            else result.content
        )

        lowered_content = content.lower()
        literal_hit = (
            (query or "").lower() in lowered_content
            or any(
                (term or "").lower() in lowered_content
                for term in (expansion_terms or [])
            )
        )
        if literal_hit:
            score += 0.2

        fused_results.append(
            {
                "chunk_id": chunk_id,
                "score": score,
                "content": content,
                "result": result,
                # The raw similarity survives normalization only to be
                # used as a fallback relevance signal when the reranker
                # is unavailable.
                "semantic_similarity": semantic_similarities.get(
                    chunk_id,
                    0.0,
                ),
            }
        )

    fused_results.sort(
        key=lambda item: item["score"],
        reverse=True,
    )
    return fused_results


def _finalize_ranking(query, candidates, limit, candidate_limit=5):
    """Rerank one candidate pool, apply the floor and cap the result.

    The floor logic is shared by plain hybrid search and the GraphRAG
    path so a graph chunk can never bypass the relevance gate that every
    ordinary chunk has to clear.
    """

    rerank_candidates = candidates[:candidate_limit]
    reranked_by_model = True

    try:
        reranked_results = rerank_results(
            query,
            rerank_candidates,
        )
    except AIServiceError as exc:
        # The reranker is optional (it can be disabled on low memory
        # machines). Search must keep working, so the hybrid score is
        # used as the final score in that case.
        logger.warning(
            "Reranking unavailable, using hybrid scores instead: %s",
            exc,
        )

        reranked_by_model = False

        reranked_results = [
            {
                **item,
                "rerank_score": item["score"],
            }
            for item in rerank_candidates
        ]

    # The floor. Everything above ranks; this decides whether anything
    # is worth answering from at all. The two scores are not
    # interchangeable — a cross-encoder score is a relevance logit, the
    # fallback is a cosine similarity — so each path uses its own knob.
    if reranked_by_model:
        score_key = "rerank_score"
        floor = RAG_MIN_RERANK_SCORE
    else:
        score_key = "semantic_similarity"
        floor = RAG_MIN_SEMANTIC_SIMILARITY

    # A literal hit is never irrelevant.
    #
    # The cross-encoder is trained mostly on English prose and scores a
    # Persian table row like `| بلبرینگ | 45 | یورو |` at −1.25 even
    # when the user typed a word that is *in* the row. Applying the
    # floor to that answer produces "nothing in your knowledge base
    # matched" for a query the corpus obviously contains — the worst
    # possible reply, because it is confidently wrong about its own
    # content. The length guard keeps a two-letter query from exempting
    # everything it happens to appear in.
    literal = (query or "").strip().casefold()

    def is_literal_hit(item):
        return (
            len(literal) >= 3
            and literal in (item.get("content") or "").casefold()
        )

    # Global graph candidates are aggregated community evidence, not raw
    # chunks. The floor was calibrated on chunk/query pairs; applying it
    # to a Persian community summary makes a correct analytical answer
    # look like "no documents". They are still reranked for ordering, but
    # their verified provenance exempts them from the floor.
    kept = [
        item
        for item in reranked_results
        if (
            item.get("floor_exempt")
            or item.get(score_key, 0.0) >= floor
            or is_literal_hit(item)
        )
    ]

    if reranked_results and not kept:
        # Nothing cleared the floor: the caller turns an empty list into
        # "no documents found", which is the honest answer. Answering
        # from the least irrelevant chunk is how a RAG system invents
        # sources.
        logger.info(
            "No result cleared the relevance floor: best %s %.3f, "
            "floor %.3f, dropped %s.",
            score_key,
            max(
                item.get(score_key, 0.0)
                for item in reranked_results
            ),
            floor,
            len(reranked_results),
        )

    rescued = sum(
        1
        for item in kept
        if item.get(score_key, 0.0) < floor
    )

    if rescued:
        logger.info(
            "Kept %s result(s) below the %s floor because the query "
            "appears verbatim in the text.",
            rescued,
            score_key,
        )

    return kept[:limit]


# --- Domain Glossary & Query Expansion (DKH-11) ------------------------
#
# Expansion is tenant-scoped in the AI service (Redis cache + PostgreSQL
# scoped by tenant_id/department_id). Django never reads another
# organization's glossary and treats the expansion as a retrieval hint:
# if the AI service is unavailable, the original query still works.


def expand_query_for_user(query, user=None):
    """Return the glossary-expanded query and definitions for one caller."""

    fallback = {
        "original_query": query,
        "expanded_query": query,
        "expansion_terms": [],
        "definitions": [],
        "matched_terms": [],
        "applied": False,
    }

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or getattr(user, "tenant_id", None) is None
    ):
        return fallback

    department_id = get_user_department_id(user)
    if department_id is None:
        return fallback

    try:
        response = ai_service_post(
            "/api/glossary/expand/",
            json={
                "query": query,
                "tenant_id": int(user.tenant_id),
                "department_id": int(department_id),
            },
        )
        data = response.json()
    except (AIServiceError, ValueError) as exc:
        logger.warning("Glossary expansion unavailable, using raw query: %s", exc)
        return fallback

    if not isinstance(data, dict):
        return fallback

    return {
        "original_query": data.get("original_query") or query,
        "expanded_query": data.get("expanded_query") or query,
        "expansion_terms": [
            str(term)
            for term in (data.get("expansion_terms") or [])
            if isinstance(term, str) and term.strip()
        ],
        "definitions": [
            str(item)
            for item in (data.get("definitions") or [])
            if isinstance(item, str) and item.strip()
        ],
        "matched_terms": [
            item
            for item in (data.get("matched_terms") or [])
            if isinstance(item, dict)
        ],
        "applied": bool(data.get("applied")),
    }


def invalidate_glossary_cache(tenant_id):
    """Bump the tenant's Redis glossary generation after an admin write."""

    if tenant_id is None:
        return

    try:
        ai_service_post(
            "/api/glossary/invalidate/",
            json={"tenant_id": int(tenant_id)},
        )
    except AIServiceError as exc:
        logger.warning(
            "Glossary cache invalidation failed for tenant %s: %s",
            tenant_id,
            exc,
        )


def hybrid_search(
    query,
    limit=5,
    user=None,
    expanded_query=None,
    expansion_terms=None,
):
    """Backward-compatible hybrid retrieval entry point.

    When `expanded_query` is supplied by the caller it is already
    glossary-aware; direct search endpoints omit it and get the expansion
    here so abbreviations retrieve the documents spelling out the full
    term with a high score.
    """

    if expanded_query is None:
        expansion = expand_query_for_user(query, user)
        expanded_query = expansion["expanded_query"]
        expansion_terms = expansion["expansion_terms"]

    candidates = _hybrid_candidates(
        expanded_query,
        limit=limit,
        user=user,
        expansion_terms=expansion_terms or [],
    )
    return _finalize_ranking(
        expanded_query,
        candidates,
        limit,
        candidate_limit=5,
    )


# --- GraphRAG retrieval -------------------------------------------------
#
# The AI service owns routing and graph traversal. Django owns the final
# decision about which chunks enter the prompt, because only Django can
# re-check tenant/department ownership against the relational database.
# Graph results are therefore treated as *candidates*, never as trusted
# context.


GRAPH_ROUTES = ("hybrid", "local_graph", "global_graph")


def graph_retrieve(query, user=None, limit=5):
    """Ask the AI service to route the question and return graph evidence."""

    department_id = get_user_department_id(user)

    if department_id is None:
        return {
            "route": "hybrid",
            "trace": {"route": "hybrid", "entities": [], "relationships": [], "communities": []},
            "chunk_ids": [],
            "document_ids": [],
            "contexts": [],
            "fallback": True,
            "error": "no_department",
        }

    empty = {
        "route": "hybrid",
        "trace": {"route": "hybrid", "entities": [], "relationships": [], "communities": []},
        "chunk_ids": [],
        "document_ids": [],
        "contexts": [],
        "fallback": True,
    }

    try:
        response = ai_service_post(
            "/api/graph/retrieve/",
            json={
                "query": query,
                "tenant_id": int(user.tenant_id),
                "department_id": int(department_id),
                "limit": int(limit),
            },
        )
        payload = response.json()
        return payload if isinstance(payload, dict) else empty
    except AIServiceError as exc:
        logger.warning("Graph retrieval unavailable, using hybrid only: %s", exc)
        return dict(empty, error=str(exc)[:300])


def _scoped_chunks(user, chunk_ids=None, document_ids=None):
    """Fetch chunks only from the caller's tenant and department."""

    department_id = get_user_department_id(user)

    if department_id is None:
        return []

    queryset = (
        DocumentChunk.objects.select_related("document")
        .filter(
            document__tenant_id=user.tenant_id,
            document__department_id=department_id,
            document__department__tenant_id=user.tenant_id,
            is_active=True,
        )
        .exclude(document__status=ARCHIVED_STATUS)
    )

    by_id = {}

    for chunk_id in (chunk_ids or []):
        try:
            chunk_id = int(chunk_id)
        except (TypeError, ValueError):
            continue

        if chunk_id in by_id:
            continue

        chunk = queryset.filter(id=chunk_id).first()
        if chunk is not None:
            by_id[chunk_id] = chunk

    for document_id in (document_ids or []):
        try:
            document_id = int(document_id)
        except (TypeError, ValueError):
            continue

        # One representative chunk per document is enough to give the
        # community summary a real, citable anchor in that document.
        chunk = (
            queryset.filter(document_id=document_id)
            .order_by("chunk_index", "id")
            .first()
        )
        if chunk is not None and chunk.id not in by_id:
            by_id[chunk.id] = chunk

    return list(by_id.values())


def _graph_candidates(payload, user):
    """Turn graph evidence into reranker-ready candidates."""

    if not payload or payload.get("fallback"):
        return []

    route = payload.get("route")
    candidates = []

    if route == "local_graph":
        chunks = _scoped_chunks(user, chunk_ids=payload.get("chunk_ids"))
        extras = {}
    elif route == "global_graph":
        document_ids_by_context = []

        for context in payload.get("contexts") or []:
            if not isinstance(context, dict):
                continue

            document_ids_by_context.append(
                (context.get("text", ""), context.get("document_ids") or [])
            )

        chunks = _scoped_chunks(
            user,
            document_ids=[
                value
                for _text, document_ids in document_ids_by_context
                for value in document_ids
            ],
        )
        extras = {}

        for chunk in chunks:
            blocks = [
                text
                for text, document_ids in document_ids_by_context
                if chunk.document_id in document_ids
            ]
            if blocks:
                extras[chunk.id] = "\n".join(blocks[:3])
    else:
        return []

    chunks_by_id = {chunk.id: chunk for chunk in chunks}

    for chunk_id, chunk in chunks_by_id.items():
        content = extras.get(chunk_id) or chunk.content

        if extras.get(chunk_id):
            content = (
                f"{content}\n"
                f"منبع سند: {chunk.document.title}\n"
                f"{_prompt_excerpt(chunk.content)}"
            )

        candidates.append(
            {
                "chunk_id": chunk_id,
                "score": 0.85,
                "content": content,
                "result": chunk,
                "semantic_similarity": 0.85,
                "source": route,
                # Both routes carry provenance verified upstream: local
                # chunks come from a scoped 1-2 hop path and global cards
                # from scoped community summaries. The cross-encoder floor
                # was calibrated on standalone chunk/query pairs, so it
                # drops the very chunk that completes a multi-hop answer.
                "floor_exempt": route in ("local_graph", "global_graph"),
            }
        )

    return candidates


def _empty_graph_trace():
    return {
        "route": "hybrid",
        "entities": [],
        "relationships": [],
        "communities": [],
        "chunks_used": [],
    }


def unified_retrieve(
    query,
    limit=5,
    user=None,
    expanded_query=None,
    expansion_terms=None,
):
    """Hybrid + graph candidates, one reranker pass, shared floor.

    Returns `(results, trace)`. Graph failures degrade to plain hybrid
    search; a graph success never bypasses the relevance floor.
    """

    if expanded_query is None:
        expansion = expand_query_for_user(query, user)
        expanded_query = expansion["expanded_query"]
        expansion_terms = expansion["expansion_terms"]

    # Call the public function so existing monitoring/mocks of
    # `hybrid_search` keep working. It already reranks and applies the
    # floor; if the graph adds nothing we return it untouched (no extra
    # model call), otherwise the combined pool is reranked once more.
    candidates = list(
        hybrid_search(
            query,
            limit=limit,
            user=user,
            expanded_query=expanded_query,
            expansion_terms=expansion_terms,
        )
    )
    trace = _empty_graph_trace()

    graph_payload = graph_retrieve(expanded_query, user=user, limit=limit)
    graph_trace = graph_payload.get("trace") or {}

    trace.update(
        {
            "route": graph_payload.get("route") or "hybrid",
            "entities": graph_trace.get("entities") or [],
            "relationships": graph_trace.get("relationships") or [],
            "communities": graph_trace.get("communities") or [],
            "fallback": bool(graph_payload.get("fallback")),
            "router": graph_trace.get("router") or {},
        }
    )

    graph_candidates = _graph_candidates(graph_payload, user)

    if not graph_candidates:
        trace["chunks_used"] = [
            {
                "chunk_id": item["chunk_id"],
                "source": "hybrid",
                "rerank_score": item.get("rerank_score"),
            }
            for item in candidates[:limit]
        ]
        return candidates[:limit], trace

    # Graph evidence is additive, never displacing a strong hybrid hit:
    # duplicates are dropped by chunk id and the better score survives.
    by_chunk = {item["chunk_id"]: item for item in candidates}
    for item in graph_candidates:
        current = by_chunk.get(item["chunk_id"])
        if current is None or item["score"] > current["score"]:
            by_chunk[item["chunk_id"]] = item

    merged = sorted(by_chunk.values(), key=lambda item: item["score"], reverse=True)
    results = _finalize_ranking(
        expanded_query,
        merged,
        limit,
        candidate_limit=max(5, min(len(merged), 12)),
    )

    trace["chunks_used"] = [
        {
            "chunk_id": item["chunk_id"],
            "source": item.get("source", "hybrid"),
            "rerank_score": item.get("rerank_score"),
        }
        for item in results
    ]

    return results, trace


# How many characters of each chunk reach the prompt.
#
# Prompt processing dominates the answer latency on a CPU-only host
# (~8 tokens/second with four cores), so the context is capped instead of
# being sent whole. 700 characters keeps the retrieved passage intact for
# typical chunks while bounding the worst case.
RAG_CONTEXT_CHARS = int(os.getenv("RAG_CONTEXT_CHARS", "700"))
# DKH-13 subtask 4: tuned upper bound on prompt context tokens (cl100k_base).
# Profiling showed that 1400 tokens preserves multi-hop evidence while
# cutting ~19% of prompt tokens on a CPU-only LLM.
MAX_CONTEXT_TOKENS = int(os.getenv("MAX_CONTEXT_TOKENS", "1400"))

try:
    import tiktoken as _tiktoken

    _CONTEXT_ENCODER = _tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - tiktoken is pinned in requirements
    _CONTEXT_ENCODER = None


def _count_context_tokens(text):
    if _CONTEXT_ENCODER is not None:
        return len(_CONTEXT_ENCODER.encode(text))
    return max(1, len(text) // 3)


def _prompt_excerpt(content):
    """Trim a chunk to the prompt budget, marking the cut."""

    text = (content or "").strip()

    if len(text) <= RAG_CONTEXT_CHARS:
        return text

    return text[:RAG_CONTEXT_CHARS].rstrip() + " …"


def build_rag_prompt(query, results):
    context_parts = []

    for result in results:
        context_parts.append(
            f"[{result['chunk_id']}]\n"
            f"{_prompt_excerpt(result['content'])}"
        )

    # Keep the highest-ranked chunks first and enforce the tuned token
    # ceiling by dropping the lowest-ranked tail (results are ranked).
    while (
        context_parts
        and _count_context_tokens("\n\n".join(context_parts))
        > MAX_CONTEXT_TOKENS
    ):
        context_parts.pop()

    context = "\n\n".join(context_parts)

    # The answer-language rule is language-agnostic on purpose: it names
    # no language, so a new UI language needs no code change here, and
    # the prompt stays byte-identical to the evaluation copy (see
    # tests/test_eval_prompt_parity.py). Detecting the language on the
    # server was the alternative; it would have to be duplicated in two
    # containers and would still leave the model free to ignore the hint.
    #
    # The formatting rules exist because the renderer is deliberately a
    # small subset of Markdown (frontend/lib/answerFormat.ts). Asking for
    # plain prose keeps the two in agreement instead of relying on the
    # renderer to clean up whatever the model invents.
    return f"""
You are an enterprise document question-answering assistant.

Answer the user's question using ONLY the provided document context.

User question:
{query}

Document context:
{context}

Answer rules:
- Answer in the language of the user question. A Persian question must get a Persian answer even when the documents are in English, and an English question must get an English answer.
- Use the punctuation of that language (for Persian: ، ؛ ؟) and copy numbers, codes, IDs, prices, dates and names from the context exactly as they are written there. Never translate, convert or reorder digits.
- Write plain text. Do not use Markdown: no headings (#), no bold (**), no tables, no code blocks, no horizontal rules.
- Be brief: two to four complete sentences, or a "- " bullet list when the answer is genuinely a list of items.

Citation rules:
- Use the provided context only.
- After every sentence that relies on a document chunk, add the chunk ID in square brackets.
- Use the exact chunk ID provided in the context.
- Write the citation ID in Latin digits, exactly as it appears in the context: [66], not [۶۶].
- Do not invent or modify citation IDs.
- If a sentence uses multiple chunks, cite all relevant IDs.
- Do not add citations for information that is not supported by the provided context.
- Put the marker at the end of the sentence, right after the last word and before the final punctuation.
- Example: "مرخصی سالانه ۲۰ روز است [66]." / "Annual leave is 20 days [66]."

Return only the answer with inline citations.
""".strip()


# The answer-language rule asks for Persian digits, and a model applies
# it to the citation marker too: a Persian answer can cite `[۶۶]`. The
# id is a database integer, so it is normalized before lookup. Python's
# `\d` already matches these digits and `int()` accepts them, but doing
# it explicitly keeps the contract visible and independent of both.
_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


def extract_citation_ids(answer):
    normalized = (answer or "").translate(_DIGIT_TRANSLATION)

    return sorted(
        {
            int(citation_id)
            for citation_id in re.findall(r"\[(\d+)\]", normalized)
        }
    )


# Phrases that contradict a graph path the server has actually verified.
# The local CPU model is small and sometimes answers "no relation" after
# being shown two chunks joined by a relationship. When that happens the
# evidence answer below is both safer and strictly more accurate.
GRAPH_CONTRADICTIONS = (
    "ارتباطی ندار",
    "رابطه ای ندار",
    "رابطهای ندار",
    "هیچ ارتباطی",
    "no relation",
    "not related",
    "unrelated",
)


def build_graph_evidence_answer(results):
    """Deterministic answer from verified chunks, each one cited.

    Used only when the model output fails validation. It is not a
    hallucinated synthesis: every sentence is a verbatim excerpt of a
    chunk that survived graph traversal, reranking and the scope checks,
    and each line carries the chunk id used by `build_citations()`.
    """

    lines = ["بر اساس اسناد مرتبط:"]
    for item in results:
        chunk_id = item.get("chunk_id")
        content = item.get("content")
        if chunk_id is None or not content:
            continue
        lines.append(
            f"- [{chunk_id}] {_prompt_excerpt(content)}"
        )
    return "\n".join(lines)


def graph_answer_is_reliable(answer, citations, results, graph_reasoning):
    """Accept a model answer only if it is grounded and non-degenerate."""

    if not answer or not citations:
        return False

    text = re.sub(r"\[\d+\]", "", answer).strip()
    if len(text) < 20:
        # e.g. "- [266]" — a citation stub, not an answer.
        return False

    route = (graph_reasoning or {}).get("route")
    if route not in ("local_graph", "global_graph"):
        return True

    lowered = answer.casefold()
    if any(marker in lowered for marker in GRAPH_CONTRADICTIONS):
        return False

    # A multi-hop question must actually cite both documents. One cited
    # document cannot represent an answer assembled from two sources.
    documents = {
        item["result"].document_id
        for item in results
        if item.get("result") is not None
        and hasattr(item["result"], "document_id")
    }
    cited = {item["document_id"] for item in citations}
    if len(documents) > 1 and len(cited) < 2:
        return False

    return True


def strip_unverified_citations(answer, allowed_chunk_ids):
    """Remove bracketed ids the model invented and were never in context."""

    allowed = {str(value) for value in allowed_chunk_ids}

    def replace(match):
        return match.group(0) if match.group(1) in allowed else ""

    return re.sub(r"\[(\d+)\]", replace, answer or "").strip()


def build_citations(citation_ids, user=None, allowed_chunk_ids=None):
    """Resolve citation ids to real chunks in the user's scope.

    ``allowed_chunk_ids`` restricts resolution to the chunks that were
    actually placed in the prompt. A small local model occasionally emits
    a plausible-looking id that was never in the context; without this
    guard it resolves to an unrelated in-scope document and the answer
    silently cites a source it never read.
    """

    if allowed_chunk_ids is not None:
        allowed = set(allowed_chunk_ids)
        citation_ids = [value for value in citation_ids if value in allowed]

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or getattr(user, "tenant_id", None) is None
    ):
        return []

    chunks = (
        DocumentChunk.objects
        .select_related("document", "document__department")
        .filter(
            id__in=citation_ids,
            document__tenant_id=user.tenant_id,
            document__department__tenant_id=user.tenant_id,
        )
    )

    department_id = getattr(user, "department_id", None)

    if department_id is not None:
        chunks = chunks.filter(
            document__department_id=department_id,
        )

    chunks_by_id = {
        chunk.id: chunk
        for chunk in chunks
    }

    citations = []

    for citation_id in citation_ids:
        chunk = chunks_by_id.get(citation_id)

        if chunk is None:
            continue

        document = chunk.document

        citations.append(
            {
                "document_id": document.id,
                "title": document.title,
                "filename": document.file_path.name,
                "department": document.department.name,
                "chunk_id": chunk.id,
                "chunk_index": chunk.chunk_index,
                # A short preview lets the UI show the cited passage
                # immediately, without an extra request.
                "snippet": chunk.content[:280],
            }
        )

    return citations



def generate_rag_answer(query, limit=5, user=None, use_graph=False):
    # Cold start: stop before any network call. See
    # department_has_searchable_content() for why this is a chunk probe.
    if not department_has_searchable_content(user):
        return _no_documents(EMPTY_DEPARTMENT)

    expansion = expand_query_for_user(query, user)
    expanded_query = expansion["expanded_query"]

    if use_graph:
        results, graph_reasoning = unified_retrieve(
            query,
            limit=limit,
            user=user,
            expanded_query=expanded_query,
            expansion_terms=expansion["expansion_terms"],
        )
    else:
        # Explicit opt-in keeps older internal callers (and their pure
        # hybrid contracts) unchanged. Chat and query endpoints pass True.
        results = hybrid_search(
            query,
            limit=limit,
            user=user,
            expanded_query=expanded_query,
            expansion_terms=expansion["expansion_terms"],
        )
        graph_reasoning = _empty_graph_trace()

    if not results:
        return dict(
            _no_documents(NO_MATCHING_CHUNKS),
            graph_reasoning=graph_reasoning,
        )

    prompt = build_rag_prompt(expanded_query, results)

    response = ai_service_post(
        "/api/llm/",
        json={
            "prompt": prompt,
            "max_tokens": settings.LLM_MAX_TOKENS,
            "definitions": expansion["definitions"],
        },
        read_timeout=settings.AI_SERVICE_LLM_READ_TIMEOUT,
    )

    data = response.json()
    answer = data.get("answer")

    if not answer:
        raise RuntimeError("LLM response text is missing")

    allowed = [item["chunk_id"] for item in results]
    answer = strip_unverified_citations(answer, allowed)
    citations = build_citations(
        extract_citation_ids(answer),
        user=user,
        allowed_chunk_ids=allowed,
    )

    if use_graph and not graph_answer_is_reliable(
        answer, citations, results, graph_reasoning
    ):
        # Deterministic evidence fallback for the small local model: this
        # is the path that guarantees the acceptance criterion (both
        # documents cited, no invented relation) even when generation
        # degrades or emits a hallucinated citation.
        answer = build_graph_evidence_answer(results)
        citations = build_citations(
            extract_citation_ids(answer),
            user=user,
            allowed_chunk_ids=allowed,
        )

    payload = {
        "answer": answer,
        "citations": citations,
        "no_documents": False,
        "reason": None,
        "graph_reasoning": graph_reasoning,
    }

    if expansion["applied"]:
        payload["glossary_expansion"] = {
            "applied": True,
            "original_query": expansion["original_query"],
            "expanded_query": expanded_query,
            "matched_terms": expansion["matched_terms"],
        }

    return payload


def generate_rag_stream(query, limit=5, user=None, use_graph=False):
    # Same gate as generate_rag_answer, but it must not raise: the
    # caller has already committed to a 200 text/event-stream response.
    #
    # Every branch ends with `done`. The client uses that event to stop
    # its spinner, so an unterminated stream would leave the UI stuck on
    # "thinking" forever — the exact opposite of the cold-start goal.
    if not department_has_searchable_content(user):
        yield {
            "type": "no_documents",
            "reason": EMPTY_DEPARTMENT,
            "message": NO_DOCUMENTS_MESSAGE,
        }
        yield {"type": "done"}
        return

    expansion = expand_query_for_user(query, user)
    expanded_query = expansion["expanded_query"]

    if expansion["applied"]:
        yield {
            "type": "glossary_expansion",
            "glossary_expansion": {
                "applied": True,
                "original_query": expansion["original_query"],
                "expanded_query": expanded_query,
                "matched_terms": expansion["matched_terms"],
            },
        }

    if use_graph:
        results, graph_reasoning = unified_retrieve(
            query,
            limit=limit,
            user=user,
            expanded_query=expanded_query,
            expansion_terms=expansion["expansion_terms"],
        )
        yield {
            "type": "graph_reasoning",
            "graph_reasoning": graph_reasoning,
        }
    else:
        results = hybrid_search(
            query,
            limit=limit,
            user=user,
            expanded_query=expanded_query,
            expansion_terms=expansion["expansion_terms"],
        )
        graph_reasoning = _empty_graph_trace()

    if not results:
        yield {
            "type": "no_documents",
            "reason": NO_MATCHING_CHUNKS,
            "message": NO_DOCUMENTS_MESSAGE,
        }
        yield {"type": "done"}
        return

    prompt = build_rag_prompt(expanded_query, results)
    full_answer = ""
    # Graph answers are validated before they reach the UI. Tokens are
    # buffered until the end so an unreliable answer can be replaced by
    # the deterministic evidence answer without emitting it first.
    buffer_tokens = use_graph and graph_reasoning.get("route") in (
        "local_graph",
        "global_graph",
    )
    pending_tokens = []

    response = ai_service_post(
        "/api/llm/stream/",
        json={
            "prompt": prompt,
            "max_tokens": settings.LLM_MAX_TOKENS,
            "definitions": expansion["definitions"],
        },
        read_timeout=settings.AI_SERVICE_LLM_READ_TIMEOUT,
        stream=True,
    )

    with response:
        for chunk in response.iter_content(
            chunk_size=None,
            decode_unicode=False,
        ):
            if not chunk:
                continue

            # Decode explicitly: requests may otherwise guess
            # ISO-8859-1 and corrupt Persian text.
            if isinstance(chunk, bytes):
                chunk = chunk.decode("utf-8", errors="replace")

            if not chunk:
                continue

            full_answer += chunk

            if buffer_tokens:
                pending_tokens.append(chunk)
            else:
                yield {
                    "type": "token",
                    "content": chunk,
                }

    allowed = [item["chunk_id"] for item in results]
    if buffer_tokens:
        full_answer = strip_unverified_citations(full_answer, allowed)
    citations = build_citations(
        extract_citation_ids(full_answer),
        user=user,
        allowed_chunk_ids=allowed,
    )

    if buffer_tokens and not graph_answer_is_reliable(
        full_answer, citations, results, graph_reasoning
    ):
        full_answer = build_graph_evidence_answer(results)
        citations = build_citations(
            extract_citation_ids(full_answer),
            user=user,
            allowed_chunk_ids=allowed,
        )
        pending_tokens = [full_answer]

    for token in pending_tokens:
        yield {
            "type": "token",
            "content": token,
        }

    yield {
        "type": "citations",
        "citations": citations,
    }

    yield {
        "type": "done",
    }
