"""DKH-12 — tenant embedding fine-tuning pipeline (subtasks 1-4)."""

import json
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from rest_framework.test import APIClient

from api.models import AnswerFeedback, ChatAnswer
from api.services import generate_embeddings
from documents.embedding_dataset import (
    DatasetBuildError,
    build_training_dataset,
    store_dataset,
)
from documents.embedding_lifecycle import activate_embedding_model
from documents.models import (
    Document,
    DocumentChunk,
    Embedding,
    TenantEmbeddingModel,
)
from documents.object_storage import get_text
from documents.tasks import (
    generate_embedding_batch,
    reindex_tenant_embeddings,
    train_tenant_embedding_model,
)
from tests.factories import (
    AdminFactory,
    AnswerFeedbackFactory,
    ChatAnswerFactory,
    DepartmentFactory,
    DocumentChunkFactory,
    DocumentFactory,
    TenantFactory,
    UserFactory,
)


@pytest.fixture(autouse=True)
def local_object_storage(settings, tmp_path):
    settings.OBJECT_STORAGE_BACKEND = "local"
    settings.LOCAL_OBJECT_STORAGE_DIR = str(tmp_path / "object-storage")
    return settings.LOCAL_OBJECT_STORAGE_DIR


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _vector(seed=0.1):
    return [seed] * 384


def _tenant_chunks(tenant, count=3, label="سیاست شماره"):
    admin = AdminFactory(tenant=tenant)
    document = DocumentFactory(
        tenant=tenant,
        department=admin.department,
        uploaded_by=admin,
        status="Indexed",
        title="راهنمای سازمان",
    )
    chunks = []
    for index in range(count):
        chunks.append(
            DocumentChunk.objects.create(
                document=document,
                chunk_index=index,
                content=(
                    f"{label} {index + 1}: مرخصی سالانه کارکنان "
                    f"بیست روز است و با تایید مدیر ثبت می‌شود."
                ),
            )
        )
    return document, chunks


def _embedder(texts):
    # Deterministic tiny vectors: similar texts share direction by index.
    vectors = []
    for index, text in enumerate(texts):
        value = 0.01 * (index + 1)
        vectors.append([value + 0.0001 * (ord(text[0]) % 7)] * 384)
    return vectors


# --- Subtask 1: dataset generation --------------------------------------


@pytest.mark.django_db
def test_build_dataset_mixes_synthetic_and_feedback_pairs():
    tenant = TenantFactory()
    document, chunks = _tenant_chunks(tenant, count=3)
    user = UserFactory(tenant=tenant, department=document.department)
    other_user = UserFactory(tenant=tenant, department=document.department)

    question = "مرخصی سالانه کارکنان چند روز است؟"
    positive_answer = ChatAnswerFactory(
        tenant=tenant,
        user=user,
        question=question,
        citations=[{"chunk_id": chunks[0].id, "document_id": document.id}],
    )
    AnswerFeedbackFactory(
        answer=positive_answer,
        user=user,
        tenant=tenant,
        is_positive=True,
    )
    negative_answer = ChatAnswerFactory(
        tenant=tenant,
        user=other_user,
        question=question,
        citations=[{"chunk_id": chunks[1].id, "document_id": document.id}],
    )
    AnswerFeedbackFactory(
        answer=negative_answer,
        user=other_user,
        tenant=tenant,
        is_positive=False,
    )

    def generator(content, count):
        return [f"پرسش سنتتیک درباره {content[:18]}؟"]

    rows, stats = build_training_dataset(
        tenant.id,
        version=1,
        max_chunks=3,
        questions_per_chunk=1,
        max_hard_negatives=2,
        min_pairs=2,
        generator=generator,
        embedder=_embedder,
    )

    sources = {row["source"] for row in rows}
    assert "synthetic" in sources
    assert "feedback_positive" in sources

    feedback_row = next(
        row for row in rows if row["source"] == "feedback_positive"
    )
    assert feedback_row["anchor"] == question
    assert feedback_row["positive"] == chunks[0].content
    # The chunk cited by the negative feedback is an explicit hard negative.
    assert chunks[1].content in feedback_row["negatives"]
    assert stats["feedback_positive"] == 1
    assert stats["feedback_negative"] == 1
    assert stats["explicit_hard_negative_rows"] == 1
    assert stats["rows_with_hard_negatives"] >= 1

    stored = store_dataset(tenant.id, 1, rows, stats)
    assert stored["dataset_key"] == f"tenants/{tenant.id}/datasets/v1"
    assert stored["counts"]["total"] == len(rows)
    manifest = json.loads(
        get_text(f"{stored['dataset_key']}/manifest.json")
    )
    assert manifest["tenant_id"] == tenant.id
    assert manifest["dataset_sha256"] == stored["dataset_sha256"]
    train_lines = [
        line
        for line in get_text(f"{stored['dataset_key']}/train.jsonl").splitlines()
        if line
    ]
    assert len(train_lines) == stored["counts"]["train"]
    first = json.loads(train_lines[0])
    assert {"anchor", "positive", "negatives", "source"} <= set(first)


@pytest.mark.django_db
def test_dataset_generation_is_tenant_scoped():
    tenant_a = TenantFactory()
    tenant_b = TenantFactory()
    _tenant_chunks(tenant_a, count=2)
    _tenant_chunks(tenant_b, count=2, label="دستور محرمانه")

    rows, stats = build_training_dataset(
        tenant_a.id,
        version=1,
        max_chunks=10,
        questions_per_chunk=1,
        max_hard_negatives=1,
        min_pairs=2,
        generator=lambda content, count: [f"پرسش {content[:15]}؟"],
        embedder=_embedder,
    )

    assert stats["chunks_considered"] == 2
    assert all(
        "مرخصی سالانه" in row["positive"] for row in rows
    )
    # Tenant B chunks never leak into tenant A positives or hard negatives.
    leaked = [
        text
        for row in rows
        for text in [row["positive"], *row["negatives"]]
        if "دستور محرمانه" in text
    ]
    assert leaked == []


@pytest.mark.django_db
def test_dataset_rejects_too_few_pairs():
    tenant = TenantFactory()
    _tenant_chunks(tenant, count=1)

    with pytest.raises(DatasetBuildError):
        build_training_dataset(
            tenant.id,
            version=1,
            max_chunks=1,
            questions_per_chunk=1,
            min_pairs=4,
            generator=lambda content, count: [f"پرسش {content[:15]}؟"],
            embedder=_embedder,
        )


# --- Subtask 2: training task and model registry ------------------------


@pytest.mark.django_db
def test_train_task_builds_dataset_calls_ai_and_registers_adapter():
    tenant = TenantFactory()
    _tenant_chunks(tenant, count=2)
    model = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=1,
        name=f"tenant-{tenant.id}-lora-v1",
        base_model_name="intfloat/multilingual-e5-small",
    )

    rows = [
        {"anchor": "q", "positive": "p", "negatives": [], "source": "synthetic"}
    ] * 4
    stored = {
        "dataset_key": f"tenants/{tenant.id}/datasets/v1",
        "dataset_sha256": "abc",
        "counts": {"total": 4, "train": 4, "val": 0},
        "manifest": {},
    }
    adapter = {
        "adapter_key": f"tenants/{tenant.id}/adapters/v1",
        "adapter_sha256": "deadbeef",
        "base_model_name": "intfloat/multilingual-e5-small",
        "metrics": {"train_loss": 0.5, "steps": 2},
        "adapter_bytes": 1234,
    }

    with patch(
        "documents.embedding_dataset.build_training_dataset",
        return_value=(rows, {"synthetic_pairs": 4}),
    ), patch(
        "documents.embedding_dataset.store_dataset",
        return_value=stored,
    ), patch(
        "api.services.train_tenant_lora_adapter",
        return_value=adapter,
    ) as train_call, patch(
        "documents.tasks.reindex_tenant_embeddings.delay",
    ) as reindex_delay:
        result = train_tenant_embedding_model.run(model.id)

    model.refresh_from_db()
    assert result["status"] == TenantEmbeddingModel.STATUS_READY
    assert model.status == TenantEmbeddingModel.STATUS_READY
    assert model.adapter_key == adapter["adapter_key"]
    assert model.adapter_sha256 == "deadbeef"
    assert model.dataset_size == 4
    assert model.metrics["training"]["train_loss"] == 0.5
    assert model.trained_at is not None
    train_call.assert_called_once()
    reindex_delay.assert_called_once_with(model.id)


@pytest.mark.django_db
def test_train_task_marks_failure_when_ai_training_fails():
    tenant = TenantFactory()
    _tenant_chunks(tenant, count=2)
    model = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=1,
        name=f"tenant-{tenant.id}-lora-v1",
        base_model_name="intfloat/multilingual-e5-small",
    )
    stored = {
        "dataset_key": f"tenants/{tenant.id}/datasets/v1",
        "dataset_sha256": "abc",
        "counts": {"total": 4, "train": 4, "val": 0},
        "manifest": {},
    }
    with patch(
        "documents.embedding_dataset.build_training_dataset",
        return_value=(
            [{"anchor": "q", "positive": "p", "negatives": [], "source": "x"}] * 4,
            {},
        ),
    ), patch(
        "documents.embedding_dataset.store_dataset",
        return_value=stored,
    ), patch(
        "api.services.train_tenant_lora_adapter",
        side_effect=RuntimeError("GPU out of memory"),
    ):
        with pytest.raises(RuntimeError):
            train_tenant_embedding_model.run(model.id)

    model.refresh_from_db()
    assert model.status == TenantEmbeddingModel.STATUS_FAILED
    assert "GPU out of memory" in model.error_message


@pytest.mark.django_db
def test_model_version_unique_and_single_active():
    tenant = TenantFactory()
    first = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=1,
        name="tenant-1-lora-v1",
        base_model_name="base",
        status=TenantEmbeddingModel.STATUS_READY,
    )
    second = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=2,
        name="tenant-1-lora-v2",
        base_model_name="base",
        status=TenantEmbeddingModel.STATUS_READY,
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        TenantEmbeddingModel.objects.create(
            tenant=tenant,
            version=1,
            name="duplicate",
            base_model_name="base",
        )

    with patch("documents.embedding_lifecycle.invalidate_embedding_adapter_cache"):
        activate_embedding_model(first)
        activate_embedding_model(second)

    first.refresh_from_db()
    second.refresh_from_db()
    assert first.is_active is False
    assert first.status == TenantEmbeddingModel.STATUS_READY
    assert second.is_active is True
    assert second.status == TenantEmbeddingModel.STATUS_ACTIVE


# --- Subtask 3: Django -> AI contract -----------------------------------


@pytest.mark.django_db
def test_generate_embeddings_passes_tenant_scope_and_returns_model_name():
    class FakeResponse:
        def json(self):
            return {
                "embeddings": [_vector()],
                "dimension": 384,
                "model_name": "tenant-1-lora-v1",
            }

    with patch(
        "api.services.ai_service_post",
        return_value=FakeResponse(),
    ) as post:
        vectors, dimension, model_name = generate_embeddings(
            ["متن آزمایشی"],
            tenant_id=7,
            model_version_id=3,
            return_model_name=True,
        )

    assert len(vectors) == 1
    assert dimension == 384
    assert model_name == "tenant-1-lora-v1"
    assert post.call_args.kwargs["json"] == {
        "texts": ["متن آزمایشی"],
        "tenant_id": 7,
        "model_version_id": 3,
    }

    # Backward-compatible call shape and two-value return.
    with patch(
        "api.services.ai_service_post",
        return_value=FakeResponse(),
    ) as post:
        vectors, dimension = generate_embeddings(["متن آزمایشی"])
    assert post.call_args.kwargs["json"] == {"texts": ["متن آزمایشی"]}
    assert dimension == 384


@pytest.mark.django_db
def test_embedding_batch_stores_model_name_returned_by_ai():
    chunk = DocumentChunkFactory()
    document = chunk.document
    document.tenant = chunk.document.uploaded_by.tenant
    document.save(update_fields=["tenant"])

    with patch(
        "documents.tasks.generate_embeddings",
        return_value=([_vector()], 384, "tenant-9-lora-v2"),
    ) as embed:
        generate_embedding_batch.run(document.id, [chunk.id])

    embedding = Embedding.objects.get(chunk=chunk)
    assert embedding.model_name == "tenant-9-lora-v2"
    assert embed.call_args.kwargs["tenant_id"] == document.tenant_id
    assert embed.call_args.kwargs["return_model_name"] is True


# --- Subtask 4: zero-downtime re-index and admin API --------------------


@pytest.mark.django_db
def test_reindex_writes_new_vectors_and_switches_atomically():
    tenant = TenantFactory()
    document, chunks = _tenant_chunks(tenant, count=2)
    for chunk in chunks:
        Embedding.objects.create(
            chunk=chunk,
            embedding_vector=_vector(0.2),
            model_name="intfloat/multilingual-e5-small",
        )

    old_active = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=1,
        name=f"tenant-{tenant.id}-lora-v1",
        base_model_name="intfloat/multilingual-e5-small",
        adapter_key=f"tenants/{tenant.id}/adapters/v1",
        adapter_sha256="a" * 64,
        status=TenantEmbeddingModel.STATUS_ACTIVE,
        is_active=True,
        progress_total=2,
        progress_processed=2,
    )
    new_version = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=2,
        name=f"tenant-{tenant.id}-lora-v2",
        base_model_name="intfloat/multilingual-e5-small",
        adapter_key=f"tenants/{tenant.id}/adapters/v2",
        adapter_sha256="b" * 64,
        status=TenantEmbeddingModel.STATUS_READY,
    )

    def fake_embed(texts, tenant_id=None, model_version_id=None, return_model_name=False):
        assert tenant_id == tenant.id
        assert model_version_id == new_version.id
        vectors = [_vector(0.3) for _ in texts]
        if return_model_name:
            return vectors, 384, new_version.name
        return vectors, 384

    with patch(
        "api.services.generate_embeddings",
        side_effect=fake_embed,
    ), patch(
        "documents.embedding_lifecycle.invalidate_embedding_adapter_cache",
    ) as invalidate:
        result = reindex_tenant_embeddings.run(new_version.id)

    new_version.refresh_from_db()
    old_active.refresh_from_db()

    assert result["status"] == TenantEmbeddingModel.STATUS_ACTIVE
    assert new_version.is_active is True
    assert new_version.status == TenantEmbeddingModel.STATUS_ACTIVE
    assert new_version.progress_processed == 2
    assert old_active.is_active is False
    assert old_active.status == TenantEmbeddingModel.STATUS_READY

    # Old vectors are kept for rollback; new vectors exist per active chunk.
    assert Embedding.objects.filter(
        model_name="intfloat/multilingual-e5-small"
    ).count() == 2
    assert Embedding.objects.filter(model_name=new_version.name).count() == 2
    invalidate.assert_called_once_with(tenant.id)


@pytest.mark.django_db
def test_reindex_failure_keeps_previous_active_version():
    tenant = TenantFactory()
    _document, chunks = _tenant_chunks(tenant, count=2)
    for chunk in chunks:
        Embedding.objects.create(
            chunk=chunk,
            embedding_vector=_vector(0.2),
            model_name=f"tenant-{tenant.id}-lora-v1",
        )

    active = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=1,
        name=f"tenant-{tenant.id}-lora-v1",
        base_model_name="base",
        adapter_key=f"tenants/{tenant.id}/adapters/v1",
        adapter_sha256="a" * 64,
        status=TenantEmbeddingModel.STATUS_ACTIVE,
        is_active=True,
        progress_total=2,
        progress_processed=2,
    )
    candidate = TenantEmbeddingModel.objects.create(
        tenant=tenant,
        version=2,
        name=f"tenant-{tenant.id}-lora-v2",
        base_model_name="base",
        adapter_key=f"tenants/{tenant.id}/adapters/v2",
        adapter_sha256="b" * 64,
        status=TenantEmbeddingModel.STATUS_READY,
    )

    with patch(
        "api.services.generate_embeddings",
        return_value=([_vector()], 384, "intfloat/multilingual-e5-small"),
    ):
        with pytest.raises(RuntimeError):
            reindex_tenant_embeddings.run(candidate.id)

    candidate.refresh_from_db()
    active.refresh_from_db()
    assert candidate.status == TenantEmbeddingModel.STATUS_FAILED
    assert candidate.is_active is False
    assert active.is_active is True
    assert active.status == TenantEmbeddingModel.STATUS_ACTIVE
    # No vectors were written for the failed candidate.
    assert not Embedding.objects.filter(model_name=candidate.name).exists()


@pytest.mark.django_db
def test_admin_embedding_api_starts_training_and_is_tenant_scoped():
    admin = AdminFactory()
    member = UserFactory(tenant=admin.tenant, department=admin.department)
    other_admin = AdminFactory()
    _tenant_chunks(admin.tenant, count=2)

    client = _client(admin)
    with patch(
        "documents.tasks.train_tenant_embedding_model.delay",
    ) as delay:
        response = client.post("/api/admin/embedding-models/train/", {}, format="json")

    assert response.status_code == 201, response.data
    assert response.data["version"] == 1
    assert response.data["status"] == TenantEmbeddingModel.STATUS_PENDING
    assert response.data["name"] == f"tenant-{admin.tenant_id}-lora-v1"
    delay.assert_called_once_with(response.data["id"])

    # A second start while the first is pending is rejected.
    assert client.post(
        "/api/admin/embedding-models/train/", {}, format="json"
    ).status_code == 409

    # Members are denied.
    assert _client(member).get("/api/admin/embedding-models/").status_code == 403
    assert _client(member).post(
        "/api/admin/embedding-models/train/", {}, format="json"
    ).status_code == 403

    # Another tenant sees none of these versions.
    foreign = _client(other_admin)
    assert foreign.get("/api/admin/embedding-models/").data["count"] == 0
    assert foreign.get(
        f"/api/admin/embedding-models/{response.data['id']}/"
    ).status_code == 404
    assert foreign.post(
        f"/api/admin/embedding-models/{response.data['id']}/activate/", {}
    ).status_code == 404


@pytest.mark.django_db
def test_admin_activate_and_rollback_switch_versions():
    admin = AdminFactory()
    _document, chunks = _tenant_chunks(admin.tenant, count=2)
    base_name = "intfloat/multilingual-e5-small"

    for chunk in chunks:
        Embedding.objects.create(
            chunk=chunk,
            embedding_vector=_vector(),
            model_name=base_name,
        )

    first = TenantEmbeddingModel.objects.create(
        tenant=admin.tenant,
        version=1,
        name=f"tenant-{admin.tenant_id}-lora-v1",
        base_model_name=base_name,
        adapter_key=f"tenants/{admin.tenant_id}/adapters/v1",
        adapter_sha256="a" * 64,
        status=TenantEmbeddingModel.STATUS_READY,
    )
    second = TenantEmbeddingModel.objects.create(
        tenant=admin.tenant,
        version=2,
        name=f"tenant-{admin.tenant_id}-lora-v2",
        base_model_name=base_name,
        adapter_key=f"tenants/{admin.tenant_id}/adapters/v2",
        adapter_sha256="b" * 64,
        status=TenantEmbeddingModel.STATUS_READY,
    )
    for model in (first, second):
        for chunk in chunks:
            Embedding.objects.create(
                chunk=chunk,
                embedding_vector=_vector(),
                model_name=model.name,
            )

    client = _client(admin)
    with patch("documents.embedding_lifecycle.invalidate_embedding_adapter_cache"):
        activated = client.post(
            f"/api/admin/embedding-models/{first.id}/activate/", {}
        )
        assert activated.status_code == 200, activated.data
        assert activated.data["is_active"] is True

        activated_second = client.post(
            f"/api/admin/embedding-models/{second.id}/activate/", {}
        )
        assert activated_second.status_code == 200
        assert activated_second.data["is_active"] is True

        # Rollback called on the active version returns to its predecessor.
        rolled_back = client.post(
            f"/api/admin/embedding-models/{second.id}/rollback/", {}
        )
        assert rolled_back.status_code == 200, rolled_back.data
        assert rolled_back.data["id"] == first.id
        assert rolled_back.data["is_active"] is True

        second.refresh_from_db()
        assert second.is_active is False
        assert second.status == TenantEmbeddingModel.STATUS_READY

        # Explicit rollback to a specific previous version also works.
        explicit = client.post(
            f"/api/admin/embedding-models/{second.id}/activate/", {}
        )
        assert explicit.status_code == 200
        back_to_first = client.post(
            f"/api/admin/embedding-models/{first.id}/rollback/", {}
        )
        assert back_to_first.status_code == 200
        assert back_to_first.data["id"] == first.id


@pytest.mark.django_db
def test_rollback_of_only_version_returns_to_base_model():
    admin = AdminFactory()
    _document, chunks = _tenant_chunks(admin.tenant, count=2)
    base_name = "intfloat/multilingual-e5-small"

    for chunk in chunks:
        Embedding.objects.create(
            chunk=chunk,
            embedding_vector=_vector(),
            model_name=base_name,
        )

    only = TenantEmbeddingModel.objects.create(
        tenant=admin.tenant,
        version=1,
        name=f"tenant-{admin.tenant_id}-lora-v1",
        base_model_name=base_name,
        adapter_key=f"tenants/{admin.tenant_id}/adapters/v1",
        adapter_sha256="a" * 64,
        status=TenantEmbeddingModel.STATUS_READY,
    )
    for chunk in chunks:
        Embedding.objects.create(
            chunk=chunk,
            embedding_vector=_vector(0.3),
            model_name=only.name,
        )

    client = _client(admin)
    with patch("documents.embedding_lifecycle.invalidate_embedding_adapter_cache"):
        assert client.post(
            f"/api/admin/embedding-models/{only.id}/activate/", {}
        ).status_code == 200

        rolled_back = client.post(
            f"/api/admin/embedding-models/{only.id}/rollback/", {}
        )
        assert rolled_back.status_code == 200, rolled_back.data
        assert rolled_back.data["rolled_back_to"] == "base"
        assert rolled_back.data["is_active"] is False
        assert rolled_back.data["status"] == TenantEmbeddingModel.STATUS_READY

        listing = client.get("/api/admin/embedding-models/")
        assert listing.data["active_model"] is None
        assert listing.data["count"] == 1

        # The version can be activated again without retraining.
        reactivated = client.post(
            f"/api/admin/embedding-models/{only.id}/activate/", {}
        )
        assert reactivated.status_code == 200
        assert reactivated.data["is_active"] is True
