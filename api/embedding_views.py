"""Admin API for tenant embedding model versions (DKH-12, subtask 4).

All views are Admin-only and derive the tenant from the JWT. A caller can
never start training, inspect, activate or roll back another
organization's adapter.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from tenants.models import Tenant

from .permissions import IsAdminUser


logger = logging.getLogger(__name__)


def _tenant_id(request):
    tenant_id = getattr(request.user, "tenant_id", None)
    if tenant_id is None:
        return None, Response(
            {"error": "Your account is not assigned to an organization."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return int(tenant_id), None


def serialize_embedding_model(model) -> dict:
    total = int(model.progress_total or 0)
    processed = int(model.progress_processed or 0)
    percent = round((processed / total) * 100, 2) if total else 0.0

    return {
        "id": model.id,
        "tenant_id": model.tenant_id,
        "version": model.version,
        "name": model.name,
        "base_model_name": model.base_model_name,
        "adapter_key": model.adapter_key,
        "adapter_sha256": model.adapter_sha256,
        "dataset_key": model.dataset_key,
        "dataset_size": model.dataset_size,
        "status": model.status,
        "is_active": model.is_active,
        "progress_total": total,
        "progress_processed": processed,
        "progress_percent": percent,
        "metrics": model.metrics or {},
        "error_message": model.error_message,
        "created_at": model.created_at.isoformat() if model.created_at else None,
        "trained_at": model.trained_at.isoformat() if model.trained_at else None,
        "activated_at": model.activated_at.isoformat() if model.activated_at else None,
    }


def _get_model(tenant_id, pk):
    from documents.models import TenantEmbeddingModel

    return TenantEmbeddingModel.objects.filter(
        pk=pk,
        tenant_id=tenant_id,
    ).first()


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_list(request):
    from documents.models import TenantEmbeddingModel

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    models = TenantEmbeddingModel.objects.filter(
        tenant_id=tenant_id,
    ).order_by("-version", "-id")

    status_filter = (request.query_params.get("status") or "").strip()
    if status_filter:
        models = models.filter(status=status_filter)

    results = [serialize_embedding_model(model) for model in models]
    return Response(
        {
            "count": len(results),
            "active_model": next(
                (item for item in results if item["is_active"]),
                None,
            ),
            "results": results,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_train(request):
    """Start the dataset -> LoRA -> re-index -> activate pipeline."""

    from documents.embedding_lifecycle import active_chunk_queryset
    from documents.models import TenantEmbeddingModel
    from documents.tasks import train_tenant_embedding_model

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    if not active_chunk_queryset(tenant_id).exists():
        return Response(
            {
                "error": (
                    "The organization has no active indexed document chunks "
                    "to train an embedding adapter."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    in_progress = TenantEmbeddingModel.objects.filter(
        tenant_id=tenant_id,
        status__in=[
            TenantEmbeddingModel.STATUS_PENDING,
            TenantEmbeddingModel.STATUS_TRAINING,
            TenantEmbeddingModel.STATUS_REINDEXING,
        ],
    ).exists()
    if in_progress:
        return Response(
            {"error": "An embedding model job is already running for this organization."},
            status=status.HTTP_409_CONFLICT,
        )

    base_model_name = getattr(
        settings,
        "EMBEDDING_BASE_MODEL_NAME",
        "intfloat/multilingual-e5-small",
    )

    try:
        with transaction.atomic():
            # Serialize version allocation per tenant.
            Tenant.objects.select_for_update().get(id=tenant_id)
            latest = (
                TenantEmbeddingModel.objects
                .filter(tenant_id=tenant_id)
                .aggregate(latest=Max("version"))
                .get("latest")
            )
            version = int(latest or 0) + 1
            model = TenantEmbeddingModel.objects.create(
                tenant_id=tenant_id,
                version=version,
                name=f"tenant-{tenant_id}-lora-v{version}",
                base_model_name=base_model_name,
                status=TenantEmbeddingModel.STATUS_PENDING,
            )
    except Exception as exc:
        logger.exception("Could not create embedding model version")
        return Response(
            {"error": f"Could not create the model version: {exc}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    try:
        train_tenant_embedding_model.delay(model.id)
    except Exception as exc:
        TenantEmbeddingModel.objects.filter(id=model.id).update(
            status=TenantEmbeddingModel.STATUS_FAILED,
            error_message=f"Could not enqueue training: {exc}"[:4000],
        )
        return Response(
            {"error": "Training queue is unavailable."},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    model.refresh_from_db()
    return Response(
        serialize_embedding_model(model),
        status=status.HTTP_201_CREATED,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_detail(request, pk):
    tenant_id, error = _tenant_id(request)
    if error:
        return error

    model = _get_model(tenant_id, pk)
    if model is None:
        return Response(
            {"error": "Embedding model version not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(serialize_embedding_model(model))


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_activate(request, pk):
    from documents.embedding_lifecycle import (
        activate_embedding_model,
        embedding_vectors_complete,
    )
    from documents.models import TenantEmbeddingModel

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    model = _get_model(tenant_id, pk)
    if model is None:
        return Response(
            {"error": "Embedding model version not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if model.is_active:
        return Response(serialize_embedding_model(model))

    if model.status not in (
        TenantEmbeddingModel.STATUS_READY,
        TenantEmbeddingModel.STATUS_ACTIVE,
    ):
        return Response(
            {"error": "Only a trained, ready model version can be activated."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not model.adapter_key:
        return Response(
            {"error": "This model version has no stored adapter."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not embedding_vectors_complete(model):
        return Response(
            {"error": "Re-indexing has not completed for this model version."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        model = activate_embedding_model(model)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(serialize_embedding_model(model))


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_rollback(request, pk):
    """Roll back to a previous version (or from the active version to its predecessor)."""

    from documents.embedding_lifecycle import (
        activate_embedding_model,
        deactivate_embedding_model,
        embedding_vectors_complete,
    )
    from documents.models import TenantEmbeddingModel

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    model = _get_model(tenant_id, pk)
    if model is None:
        return Response(
            {"error": "Embedding model version not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    target = model

    if model.is_active:
        target = (
            TenantEmbeddingModel.objects
            .filter(
                tenant_id=tenant_id,
                version__lt=model.version,
                adapter_key__gt="",
                status__in=[
                    TenantEmbeddingModel.STATUS_READY,
                    TenantEmbeddingModel.STATUS_ACTIVE,
                ],
            )
            .order_by("-version")
            .first()
        )
        if target is None:
            # No earlier adapter exists: revert to the shared base model.
            deactivated = deactivate_embedding_model(model)
            payload = serialize_embedding_model(deactivated)
            payload["rolled_back_to"] = "base"
            return Response(payload)
    elif target.is_active:
        return Response(serialize_embedding_model(target))

    if not target.adapter_key:
        return Response(
            {"error": "The target model version has no stored adapter."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if target.status not in (
        TenantEmbeddingModel.STATUS_READY,
        TenantEmbeddingModel.STATUS_ACTIVE,
    ):
        return Response(
            {"error": "The target model version is not ready for rollback."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not embedding_vectors_complete(target):
        return Response(
            {"error": "Re-indexing has not completed for the target version."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        target = activate_embedding_model(target)
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    return Response(serialize_embedding_model(target))


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def embedding_model_reindex(request, pk):
    """Re-run background re-indexing for an existing trained version."""

    from documents.models import TenantEmbeddingModel
    from documents.tasks import reindex_tenant_embeddings

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    model = _get_model(tenant_id, pk)
    if model is None:
        return Response(
            {"error": "Embedding model version not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not model.adapter_key:
        return Response(
            {"error": "This model version has no stored adapter."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if model.status == TenantEmbeddingModel.STATUS_TRAINING:
        return Response(
            {"error": "Training is still running for this model version."},
            status=status.HTTP_409_CONFLICT,
        )

    TenantEmbeddingModel.objects.filter(id=model.id).update(
        status=TenantEmbeddingModel.STATUS_READY,
        error_message="",
    )
    try:
        reindex_tenant_embeddings.delay(model.id)
    except Exception as exc:
        return Response(
            {"error": f"Could not enqueue re-indexing: {exc}"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    model.refresh_from_db()
    return Response(
        serialize_embedding_model(model),
        status=status.HTTP_202_ACCEPTED,
    )
