import hashlib
import logging
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from api.services import (
    cleanup_graph_document,
    extract_graph_entities,
    generate_embeddings,
    rebuild_department_communities as rebuild_department_communities_api,
    upsert_graph_entities,
)

from .models import (
    Document,
    DocumentChunk,
    Embedding,
    GraphCommunityRebuildState,
    GraphCommunitySummary,
    TenantEmbeddingModel,
)
from .chunking import chunk_text
from .cleanup import purge_superseded_versions
from .extractors.pdf import extract_pdf_text
from .extractors.txt import extract_txt_text
from .extractors.word import extract_word_text
from .filetypes import (
    EMAIL_FILE_TYPES,
    IMAGE_FILE_TYPES,
    TABULAR_FILE_TYPES,
)
from .versioning import ARCHIVED_STATUS

logger = logging.getLogger(__name__)
EMBEDDING_BATCH_SIZE = 16
# One LLM call per batch of chunks: small enough to stay under the model's
# context window, large enough not to pay a round-trip per chunk.
GRAPH_EXTRACT_BATCH_SIZE = 16


@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=60,
    retry_kwargs={"max_retries": 3},
)
def process_document(document_id: int):
    """
    Extract, chunk, store chunks, and enqueue embedding batches.
    """

    document = None

    try:
        document = Document.objects.get(id=document_id)

        # The version may have been superseded between the upload and
        # this task running. Resurrecting it here would put an obsolete
        # procedure back into the index, so the task declines instead.
        if document.status == ARCHIVED_STATUS:
            logger.info(
                "Skipping processing for archived document %s.",
                document_id,
            )
            return {
                "document_id": document_id,
                "skipped": "archived",
            }

        document.status = "Processing"
        document.save(update_fields=["status"])

        chunks = None

        with document.file_path.open("rb") as file:
            if document.file_type == "application/pdf":
                # A scanned PDF has no text layer. The extractor keeps
                # the text of real pages and sends only image-only ones
                # to Tesseract, in the worker rather than the web proc.
                extracted_text = extract_pdf_text(file)

            elif document.file_type == "text/plain":
                extracted_text = extract_txt_text(file)

            elif document.file_type in (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/msword",
            ):
                extracted_text = extract_word_text(file)

            elif document.file_type in TABULAR_FILE_TYPES:
                # Imported here rather than at module scope: `views.py`
                # imports this module to enqueue the task, so a
                # top-level import would pull pandas into every web
                # process — a hundred megabytes and a noticeable slice
                # of boot time for a branch only the worker reaches.
                from .extractors.tabular import extract_tabular_rows

                # A table is chunked by row, not by token count: the
                # generic chunker cuts mid-row and drops the header, and
                # a passage of bare cells answers nothing.
                chunks = extract_tabular_rows(
                    file,
                    document.file_type,
                )

            elif document.file_type in EMAIL_FILE_TYPES:
                from .extractors.email import extract_email_chunks

                # An email is chunked by its own rules: the header block
                # is glued to the first passage and repeated on every
                # continuation, so a search for the sender or the
                # subject works wherever the chunk boundary landed.
                chunks = extract_email_chunks(file)

            elif document.file_type in IMAGE_FILE_TYPES:
                # No text can be selected from a photograph: this is
                # the only path that reaches OCR for an image upload.
                from .extractors.ocr import extract_image_text

                extracted_text = extract_image_text(file)

            else:
                raise ValueError(
                    f"Unsupported file type: {document.file_type}"
                )

        if chunks is None:
            chunks = chunk_text(
                extracted_text,
                chunk_size=400,
                overlap_percent=10,
            )

        if not chunks:
            raise ValueError("No text chunks were generated.")

        with transaction.atomic():
            DocumentChunk.objects.filter(
                document=document
            ).delete()

            chunk_objects = [
                DocumentChunk(
                    document=document,
                    content=chunk,
                    chunk_index=index,
                )
                for index, chunk in enumerate(chunks)
            ]

            DocumentChunk.objects.bulk_create(chunk_objects)

        chunk_ids = list(
            DocumentChunk.objects.filter(
                document=document
            ).values_list("id", flat=True)
        )

        for start in range(0, len(chunk_ids), EMBEDDING_BATCH_SIZE):
            batch_ids = chunk_ids[
                start:start + EMBEDDING_BATCH_SIZE
            ]

            generate_embedding_batch.delay(
                document.id,
                batch_ids,
            )

        return {
            "document_id": document.id,
            "chunks_created": len(chunk_ids),
            "batches_created": (
                (len(chunk_ids) + EMBEDDING_BATCH_SIZE - 1)
                // EMBEDDING_BATCH_SIZE
            ),
            "status": document.status,
        }

    except Exception:
        if document is not None:
            try:
                document.status = "Failed"
                document.save(update_fields=["status"])
            except Exception:
                logger.exception(
                     "Failed to update document %s status to Failed",
                     document.id,
              )

        raise
@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=60,
    retry_kwargs={"max_retries": 3},
)
def generate_embedding_batch(document_id: int, chunk_ids: list[int]):
    """
    Generate embeddings for one batch and mark the document as Indexed
    after all chunks have embeddings.
    """

    chunks = list(
        DocumentChunk.objects.filter(
            id__in=chunk_ids,
            document_id=document_id,
            # A tombstoned chunk belongs to a version that has already
            # been purged. Embedding it would pay for inference whose
            # only possible outcome is a vector we then delete.
            is_active=True,
        ).order_by("chunk_index")
    )

    if not chunks:
        return {
            "document_id": document_id,
            "count": 0,
        }

    # Check before paying for the embedding call: an archived version
    # must not consume inference, and must not get its vectors back.
    current_status = (
        Document.objects
        .filter(id=document_id)
        .values_list("status", flat=True)
        .first()
    )

    if current_status == ARCHIVED_STATUS:
        Embedding.objects.filter(chunk_id__in=chunk_ids).delete()

        logger.info(
            "Skipping embeddings for archived document %s.",
            document_id,
        )

        return {
            "document_id": document_id,
            "count": 0,
            "skipped": "archived",
        }

    texts = [chunk.content for chunk in chunks]

    tenant_id = (
        Document.objects
        .filter(id=document_id)
        .values_list("tenant_id", flat=True)
        .first()
    )

    embedding_result = generate_embeddings(
        texts,
        tenant_id=tenant_id,
        return_model_name=True,
    )
    if len(embedding_result) == 3:
        vectors, dimension, model_name = embedding_result
    else:
        # Backward compatibility for callers/tests that mock the old
        # two-value return shape.
        vectors, dimension = embedding_result
        model_name = getattr(
            settings,
            "EMBEDDING_BASE_MODEL_NAME",
            "intfloat/multilingual-e5-small",
        )

    if len(vectors) != len(chunks):
        raise ValueError(
            "Embedding count does not match chunk count."
        )

    embedding_objects = [
        Embedding(
            chunk=chunk,
            embedding_vector=vector,
            model_name=model_name,
        )
        for chunk, vector in zip(chunks, vectors)
    ]

    with transaction.atomic():
        Embedding.objects.bulk_create(
            embedding_objects,
            ignore_conflicts=True,
        )

        # Lock the row before deciding anything: the archiving side
        # takes the same lock, so one of the two orders always wins
        # cleanly. Without it, an archive that commits between the
        # insert and this read would leave vectors on an archived
        # document — invisible today, but one restore away from being
        # citable again.
        document = (
            Document.objects
            .select_for_update()
            .get(id=document_id)
        )

        if document.status == ARCHIVED_STATUS:
            Embedding.objects.filter(chunk_id__in=chunk_ids).delete()

            logger.info(
                "Document %s was archived during embedding; vectors dropped.",
                document_id,
            )

            return {
                "document_id": document_id,
                "chunks_processed": len(chunks),
                "dimension": dimension,
                "status": document.status,
                "skipped": "archived",
            }

        total_chunks = DocumentChunk.objects.filter(
            document_id=document_id,
            is_active=True,
        ).count()

        total_embeddings = Embedding.objects.filter(
            chunk__document_id=document_id,
        ).count()

        if (
            total_chunks > 0
            and total_embeddings == total_chunks
        ):
            document.status = "Indexed"
            document.save(update_fields=["status"])

            # Only now is the replacement usable, so only now is it
            # safe to erase what it replaced. `on_commit` keeps the
            # worker from picking up a row that is still "Processing"
            # and skipping the cleanup as a no-op.
            #
            # A first upload has nothing to retire, and skipping the
            # enqueue here keeps the queue free of one no-op task per
            # document the platform has ever seen.
            if document.parent_document_id is not None:
                transaction.on_commit(
                    lambda: cleanup_superseded_document.delay(
                        document_id
                    )
                )

            # Graph extraction is a projection of the indexed text, so it
            # starts only after every chunk has a vector. It never blocks
            # the embedding worker's response.
            active_chunk_ids = list(
                DocumentChunk.objects.filter(
                    document_id=document_id,
                    is_active=True,
                ).values_list("id", flat=True)
            )
            transaction.on_commit(
                lambda: extract_document_graph.delay(
                    document_id,
                    active_chunk_ids,
                )
            )

    return {
        "document_id": document_id,
        "chunks_processed": len(chunks),
        "dimension": dimension,
        "status": document.status,
    }


@shared_task(
    name="documents.extract_document_graph",
    autoretry_for=(Exception,),
    # A short AI-service restart used to burn all three retries in
    # seconds. A slower curve keeps the task alive across a deploy.
    retry_backoff=5,
    retry_backoff_max=300,
    retry_kwargs={"max_retries": 6},
)
def extract_document_graph(document_id: int, chunk_ids: list[int]):
    """
    Project indexed chunks into the graph without blocking the request path.

    One botched LLM answer is recorded and skipped, not retried forever:
    the deterministic normalisation and upsert are still called for the
    remaining batches.
    """

    document = (
        Document.objects
        .filter(id=document_id)
        .values("tenant_id", "department_id", "status")
        .first()
    )

    if document is None or document["status"] == ARCHIVED_STATUS:
        return {"document_id": document_id, "skipped": "archived_or_missing"}

    chunks = list(
        DocumentChunk.objects.filter(
            id__in=chunk_ids,
            document_id=document_id,
            is_active=True,
        ).order_by("chunk_index")
    )

    if not chunks:
        return {"document_id": document_id, "chunks": 0}

    entities = 0
    relationships = 0
    errors = []

    for start in range(0, len(chunks), GRAPH_EXTRACT_BATCH_SIZE):
        batch = chunks[start:start + GRAPH_EXTRACT_BATCH_SIZE]
        payload = extract_graph_entities(
            [
                {
                    "chunk_id": chunk.id,
                    "document_id": document_id,
                    "text": chunk.content,
                }
                for chunk in batch
            ],
            tenant_id=document["tenant_id"],
            department_id=document["department_id"],
        )

        if payload.get("error"):
            errors.append(str(payload["error"])[:200])
            continue

        written = upsert_graph_entities(payload)
        entities += written.get("entities_written", 0)
        relationships += written.get("relationships_written", 0)

    return {
        "document_id": document_id,
        "chunks": len(chunks),
        "entities_written": entities,
        "relationships_written": relationships,
        "errors": errors,
    }


@shared_task(
    name="documents.cleanup_document_graph",
    autoretry_for=(Exception,),
    retry_backoff=5,
    retry_backoff_max=300,
    retry_kwargs={"max_retries": 6},
)
def cleanup_document_graph_task(
    tenant_id: int,
    department_id: int,
    document_id: int,
    chunk_ids: list[int] | None = None,
):
    """Delete a document's graph projection, including orphaned entities."""

    return cleanup_graph_document(
        tenant_id=tenant_id,
        department_id=department_id,
        document_id=document_id,
        chunk_ids=chunk_ids or [],
    )


@shared_task(
    name="documents.cleanup_superseded_document",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=120,
    retry_kwargs={"max_retries": 5},
)
def cleanup_superseded_document(document_id: int):
    """
    Take every version that `document_id` replaced out of the index.

    Enqueued when a replacement finishes indexing, and only then: the
    old version must stay searchable for as long as the new one is not.
    A document that never reaches `Indexed` therefore never triggers a
    purge, which is the correct outcome — its predecessor is still the
    best answer available.

    The task is safe to run twice, out of order, or for a document that
    was deleted meanwhile. Celery can deliver the same message more than
    once; the purge is written so that the second delivery is a no-op.
    """

    document = (
        Document.objects
        .filter(pk=document_id)
        .first()
    )

    if document is None:
        logger.info(
            "Cleanup skipped: document %s no longer exists.",
            document_id,
        )

        return {"document_id": document_id, "skipped": "missing"}

    if document.status != "Indexed":
        # Either the replacement failed, or it was itself superseded
        # before this task ran. In both cases the newest version's own
        # cleanup will walk the chain and cover these rows.
        logger.info(
            "Cleanup skipped: document %s is %s, not Indexed.",
            document_id,
            document.status,
        )

        return {
            "document_id": document_id,
            "skipped": "not_indexed",
            "status": document.status,
        }

    summary = purge_superseded_versions(document)

    logger.info(
        "Cleanup for document %s: %s version(s), %s chunk(s), "
        "%s vector(s).",
        document_id,
        summary["versions_purged"],
        summary["chunks_tombstoned"],
        summary["embeddings_deleted"],
    )

    # The graph is a projection of the searchable text, so it is purged
    # on the same trigger and only after the replacement is usable. The
    # AI service deletes orphaned entities but keeps nodes still shared
    # with a live document.
    for result in summary.get("results", []):
        old_id = result.get("document_id")

        if not old_id or result.get("skipped"):
            continue

        old = (
            Document.objects
            .filter(id=old_id)
            .values("tenant_id", "department_id")
            .first()
        )

        if old is None:
            continue

        old_chunk_ids = list(
            DocumentChunk.objects
            .filter(document_id=old_id)
            .values_list("id", flat=True)
        )

        transaction.on_commit(
            lambda tenant=old["tenant_id"], dept=old["department_id"],
            doc=old_id, chunks=old_chunk_ids: (
                cleanup_document_graph_task.delay(
                    tenant, dept, doc, chunks
                )
            )
        )

    return summary


def community_source_signature(tenant_id: int, department_id: int) -> str:
    """Hash the live document set of one scope; any version change moves it."""

    rows = list(
        Document.objects
        .filter(
            tenant_id=tenant_id,
            department_id=department_id,
            status="Indexed",
        )
        .order_by("id")
        .values_list("id", "purged_at")
    )
    payload = "|".join(
        f"{doc_id}:{purged.isoformat() if purged else ''}"
        for doc_id, purged in rows
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]


@shared_task(
    name="documents.rebuild_department_communities",
    autoretry_for=(Exception,),
    retry_backoff=5,
    retry_backoff_max=300,
    retry_kwargs={"max_retries": 6},
)
def rebuild_department_communities(tenant_id: int, department_id: int):
    """Write one department's detected communities and vectors to PostgreSQL."""

    tenant_id, department_id = int(tenant_id), int(department_id)
    if tenant_id <= 0 or department_id <= 0:
        raise ValueError("tenant_id and department_id must be positive")

    signature = community_source_signature(tenant_id, department_id)
    result = rebuild_department_communities_api(
        tenant_id=tenant_id,
        department_id=department_id,
    )
    hierarchy = result.get("hierarchy") or {}
    summaries = result.get("summaries") or []

    metadata = {
        community["community_id"]: community
        for level in hierarchy.get("levels", [])
        for community in level
    }

    kept: set[str] = set()
    written = 0

    with transaction.atomic():
        for row in summaries:
            community_id = row.get("community_id")
            vector = row.get("embedding") or []

            if not community_id or len(vector) != 384:
                continue

            info = metadata.get(community_id, {})
            GraphCommunitySummary.objects.update_or_create(
                tenant_id=tenant_id,
                department_id=department_id,
                community_id=community_id,
                defaults={
                    "level": int(info.get("level", 0)),
                    "parent_community_id": str(info.get("parent_id", "") or ""),
                    "title": str(row.get("title", ""))[:255],
                    "summary_fa": str(row.get("summary_fa", "")),
                    "summary_en": str(row.get("summary_en", "")),
                    "key_points": list(row.get("key_points", []))[:5],
                    "source_documents": [
                        int(item) for item in row.get("source_documents", [])
                    ],
                    "entity_count": int(info.get("size", 0)),
                    "score": float(info.get("score", 0.0)),
                    "summary_vector": [float(value) for value in vector],
                    "source_signature": signature,
                },
            )
            kept.add(community_id)
            written += 1

        GraphCommunitySummary.objects.filter(
            tenant_id=tenant_id,
            department_id=department_id,
        ).exclude(community_id__in=kept).delete()

        state, _created = GraphCommunityRebuildState.objects.get_or_create(
            tenant_id=tenant_id,
            department_id=department_id,
        )
        state.source_signature = signature
        state.pending_signature = ""
        state.last_rebuilt_at = timezone.now()
        state.last_error = str(result.get("error", "") or "")[:500]
        state.save(
            update_fields=[
                "source_signature", "pending_signature",
                "last_rebuilt_at", "last_error",
            ]
        )

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "communities_written": written,
        "signature": signature,
        "error": result.get("error"),
    }


@shared_task(
    name="documents.schedule_community_rebuilds",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=120,
    retry_kwargs={"max_retries": 3},
)
def schedule_community_rebuilds():
    """Beat entry point: enqueue rebuilds only for scopes that changed."""

    scopes = list(
        Document.objects
        .filter(status="Indexed", tenant__isnull=False)
        .order_by()
        .values_list("tenant_id", "department_id")
        .distinct()
    )
    enqueued = 0

    for tenant_id, department_id in scopes:
        signature = community_source_signature(tenant_id, department_id)
        state, _created = GraphCommunityRebuildState.objects.get_or_create(
            tenant_id=tenant_id,
            department_id=department_id,
        )

        if state.source_signature == signature:
            continue
        if state.pending_signature == signature:
            continue

        state.pending_signature = signature
        state.save(update_fields=["pending_signature"])
        rebuild_department_communities.delay(tenant_id, department_id)
        enqueued += 1

    return {"scopes": len(scopes), "enqueued": enqueued}


# --- Tenant embedding model pipeline (DKH-12) ---------------------------


@shared_task(
    name="documents.build_tenant_embedding_dataset",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=120,
    retry_kwargs={"max_retries": 2},
)
def build_tenant_embedding_dataset(tenant_id: int, version: int = 1):
    """Subtask 1 entry point: build and store one tenant's dataset."""

    from .embedding_dataset import build_training_dataset, store_dataset

    rows, stats = build_training_dataset(tenant_id, version=version)
    stored = store_dataset(tenant_id, version, rows, stats)
    return {
        "tenant_id": int(tenant_id),
        "version": int(version),
        "dataset_key": stored["dataset_key"],
        "dataset_sha256": stored["dataset_sha256"],
        "counts": stored["counts"],
        "stats": stats,
    }


@shared_task(
    name="documents.train_tenant_embedding_model",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_kwargs={"max_retries": 2},
)
def train_tenant_embedding_model(model_id: int):
    """Subtask 2: build dataset -> LoRA train -> upload adapter -> enqueue reindex."""

    from api.services import train_tenant_lora_adapter

    from .embedding_dataset import (
        DatasetBuildError,
        build_training_dataset,
        store_dataset,
    )

    try:
        model = TenantEmbeddingModel.objects.get(id=model_id)
    except TenantEmbeddingModel.DoesNotExist:
        return {"model_id": model_id, "skipped": "missing"}

    if model.status not in (
        TenantEmbeddingModel.STATUS_PENDING,
        TenantEmbeddingModel.STATUS_FAILED,
    ):
        return {"model_id": model_id, "skipped": model.status}

    model.status = TenantEmbeddingModel.STATUS_TRAINING
    model.error_message = ""
    model.save(update_fields=["status", "error_message"])

    try:
        rows, stats = build_training_dataset(
            model.tenant_id,
            version=model.version,
        )
        stored = store_dataset(
            model.tenant_id,
            model.version,
            rows,
            stats,
        )

        model.dataset_key = stored["dataset_key"]
        model.dataset_size = stored["counts"]["total"]
        model.metrics = {
            **(model.metrics or {}),
            "dataset": stored["counts"],
            "dataset_stats": stats,
            "dataset_sha256": stored["dataset_sha256"],
        }
        model.save(
            update_fields=[
                "dataset_key",
                "dataset_size",
                "metrics",
            ]
        )

        result = train_tenant_lora_adapter(
            tenant_id=model.tenant_id,
            version=model.version,
            dataset_key=stored["dataset_key"],
            base_model_name=model.base_model_name,
        )

        model.refresh_from_db()
        model.adapter_key = result.get("adapter_key") or ""
        model.adapter_sha256 = result.get("adapter_sha256") or ""
        model.base_model_name = (
            result.get("base_model_name") or model.base_model_name
        )
        model.metrics = {
            **(model.metrics or {}),
            "training": result.get("metrics") or {},
            "adapter_bytes": result.get("adapter_bytes"),
        }
        model.status = TenantEmbeddingModel.STATUS_READY
        model.trained_at = timezone.now()
        model.save(
            update_fields=[
                "adapter_key",
                "adapter_sha256",
                "base_model_name",
                "metrics",
                "status",
                "trained_at",
            ]
        )

        reindex_tenant_embeddings.delay(model.id)
        return {
            "model_id": model.id,
            "status": model.status,
            "adapter_key": model.adapter_key,
        }
    except Exception as exc:
        TenantEmbeddingModel.objects.filter(id=model_id).update(
            status=TenantEmbeddingModel.STATUS_FAILED,
            error_message=str(exc)[:4000],
        )
        if isinstance(exc, DatasetBuildError):
            raise
        raise


@shared_task(
    name="documents.reindex_tenant_embeddings",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_kwargs={"max_retries": 2},
)
def reindex_tenant_embeddings(model_id: int):
    """Subtask 4: embed every active chunk with the new version, then switch.

    Search keeps using the previously active model version for the whole
    job because new vectors are written under the new `model_name` and
    only become visible when the active pointer flips atomically.
    """

    from api.services import generate_embeddings

    from .embedding_lifecycle import (
        activate_embedding_model,
        active_chunk_queryset,
        embedding_vectors_complete,
    )

    try:
        model = TenantEmbeddingModel.objects.get(id=model_id)
    except TenantEmbeddingModel.DoesNotExist:
        return {"model_id": model_id, "skipped": "missing"}

    if not model.adapter_key:
        return {"model_id": model_id, "skipped": "no_adapter"}

    tenant_id = model.tenant_id
    lock_key = f"embedding_reindex:{tenant_id}"
    if not cache.add(lock_key, str(model.id), timeout=60 * 60 * 6):
        return {"model_id": model_id, "skipped": "locked"}

    try:
        chunks = list(
            active_chunk_queryset(tenant_id).order_by("id")
        )
        total = len(chunks)
        model.status = TenantEmbeddingModel.STATUS_REINDEXING
        model.progress_total = total
        model.progress_processed = 0
        model.error_message = ""
        model.save(
            update_fields=[
                "status",
                "progress_total",
                "progress_processed",
                "error_message",
            ]
        )

        batch_size = max(
            1,
            int(getattr(settings, "EMBEDDING_REINDEX_BATCH_SIZE", 32)),
        )
        processed = 0

        for start in range(0, total, batch_size):
            batch = chunks[start:start + batch_size]
            texts = [chunk.content for chunk in batch]
            result = generate_embeddings(
                texts,
                tenant_id=tenant_id,
                model_version_id=model.id,
                return_model_name=True,
            )
            if len(result) == 3:
                vectors, _dimension, used_model_name = result
            else:
                vectors, _dimension = result
                used_model_name = model.name

            if used_model_name != model.name:
                raise RuntimeError(
                    "The AI service did not use the requested adapter "
                    f"({used_model_name!r} != {model.name!r})."
                )

            if len(vectors) != len(batch):
                raise ValueError(
                    "Embedding count does not match chunk count during re-index."
                )

            Embedding.objects.bulk_create(
                [
                    Embedding(
                        chunk=chunk,
                        embedding_vector=vector,
                        model_name=model.name,
                    )
                    for chunk, vector in zip(batch, vectors)
                ],
                update_conflicts=True,
                unique_fields=["chunk", "model_name"],
                update_fields=["embedding_vector"],
            )

            processed += len(batch)
            TenantEmbeddingModel.objects.filter(id=model.id).update(
                progress_processed=processed
            )

        if not embedding_vectors_complete(model):
            raise RuntimeError(
                "Re-index finished but some active chunks have no vector "
                "for this model version."
            )

        activate_embedding_model(model)
        return {
            "model_id": model.id,
            "status": TenantEmbeddingModel.STATUS_ACTIVE,
            "processed": processed,
            "total": total,
        }
    except Exception as exc:
        TenantEmbeddingModel.objects.filter(id=model.id).update(
            status=TenantEmbeddingModel.STATUS_FAILED,
            error_message=str(exc)[:4000],
        )
        raise
    finally:
        cache.delete(lock_key)