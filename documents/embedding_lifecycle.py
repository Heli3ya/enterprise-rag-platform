"""Atomic activation and coverage checks for tenant embedding model versions."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from api.services import invalidate_embedding_adapter_cache

from .models import DocumentChunk, Embedding, TenantEmbeddingModel
from .versioning import ARCHIVED_STATUS


def active_chunk_queryset(tenant_id: int):
    return (
        DocumentChunk.objects
        .filter(
            document__tenant_id=int(tenant_id),
            is_active=True,
        )
        .exclude(document__status=ARCHIVED_STATUS)
    )


def embedding_vectors_complete(model: TenantEmbeddingModel) -> bool:
    """True when every active chunk has a vector for this model version."""

    chunks = active_chunk_queryset(model.tenant_id)
    total = chunks.count()
    if total == 0:
        return False
    have = Embedding.objects.filter(
        chunk_id__in=chunks.values("id"),
        model_name=model.name,
    ).count()
    return have >= total


def activate_embedding_model(model: TenantEmbeddingModel) -> TenantEmbeddingModel:
    """Atomically make one ready version active for its tenant.

    The old version's vectors stay in `Embedding` so a later rollback only
    needs to flip the pointer again. The AI service cache is invalidated
    after the commit so the next request resolves the new adapter.
    """

    tenant_id = model.tenant_id
    now = timezone.now()

    with transaction.atomic():
        locked = (
            TenantEmbeddingModel.objects
            .select_for_update()
            .get(id=model.id)
        )
        if locked.status not in (
            TenantEmbeddingModel.STATUS_READY,
            TenantEmbeddingModel.STATUS_ACTIVE,
            TenantEmbeddingModel.STATUS_REINDEXING,
        ):
            raise ValueError(
                "Only a trained, ready model version can be activated."
            )

        previous = list(
            TenantEmbeddingModel.objects
            .select_for_update()
            .filter(tenant_id=tenant_id, is_active=True)
            .exclude(id=locked.id)
        )

        for old in previous:
            old.is_active = False
            old.status = TenantEmbeddingModel.STATUS_READY
            old.save(update_fields=["is_active", "status"])

        locked.is_active = True
        locked.status = TenantEmbeddingModel.STATUS_ACTIVE
        locked.activated_at = now
        locked.error_message = ""
        locked.save(
            update_fields=[
                "is_active",
                "status",
                "activated_at",
                "error_message",
            ]
        )

    invalidate_embedding_adapter_cache(tenant_id)
    return TenantEmbeddingModel.objects.get(id=model.id)


def deactivate_embedding_model(model: TenantEmbeddingModel) -> TenantEmbeddingModel:
    """Return a tenant to the shared base model when no earlier version exists.

    The trained version and its vectors are kept (status `ready`), so it can
    be activated again later without retraining.
    """

    tenant_id = model.tenant_id

    with transaction.atomic():
        locked = (
            TenantEmbeddingModel.objects
            .select_for_update()
            .get(id=model.id)
        )
        if not locked.is_active:
            return locked
        locked.is_active = False
        locked.status = TenantEmbeddingModel.STATUS_READY
        locked.save(update_fields=["is_active", "status"])

    invalidate_embedding_adapter_cache(tenant_id)
    return TenantEmbeddingModel.objects.get(id=model.id)
