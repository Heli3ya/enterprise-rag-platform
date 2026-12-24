"""
Sub-task 4 — the graph projection follows the document lifecycle.

Extraction is queued only after indexing; cleanup of an archived version
is queued by the same worker that purges its vectors; a delete queues
cleanup with the scope captured before the rows are gone.
"""

from unittest.mock import patch

import pytest

from documents.models import Embedding
from documents.tasks import (
    cleanup_document_graph_task,
    cleanup_superseded_document,
    extract_document_graph,
    generate_embedding_batch,
)
from tests.factories import DocumentChunkFactory, DocumentFactory, UserFactory


def build_document(user, *, status="Indexed", version=1, parent=None):
    document = DocumentFactory(
        uploaded_by=user,
        department=user.department,
        tenant=user.tenant,
        title="قرارداد گراف",
        status=status,
        version=version,
        parent_document=parent,
    )
    chunk = DocumentChunkFactory(
        document=document,
        chunk_index=0,
        content="قرارداد BR-2026-118 بین دپارتمان منابع انسانی وCompany الف.",
    )
    return document, chunk


def fake_embeddings(texts, tenant_id=None, return_model_name=False, **kwargs):
    vectors = [[0.0] * 384 for _ in texts]
    if return_model_name:
        return vectors, 384, "intfloat/multilingual-e5-small"
    return vectors, 384


@pytest.mark.django_db
def test_extraction_task_sends_batches_and_upserts():
    user = UserFactory()
    document, chunk = build_document(user)

    payload = {
        "tenant_id": document.tenant_id,
        "department_id": document.department_id,
        "document_id": document.id,
        "chunk_ids": [chunk.id],
        "entities": [{"name": "قرارداد BR-2026-118", "type": "Contract"}],
        "relationships": [],
    }

    with patch(
        "documents.tasks.extract_graph_entities",
        return_value=payload,
    ) as extract, patch(
        "documents.tasks.upsert_graph_entities",
        return_value={"entities_written": 1, "relationships_written": 0},
    ) as upsert:
        result = extract_document_graph.run(document.id, [chunk.id])

    assert result["entities_written"] == 1
    assert extract.call_args.args[0][0]["chunk_id"] == chunk.id
    assert extract.call_args.kwargs["tenant_id"] == document.tenant_id
    assert upsert.call_args.args[0] == payload


@pytest.mark.django_db
def test_archived_documents_are_not_sent_to_the_llm():
    user = UserFactory()
    document, chunk = build_document(user, status="Archived")

    with patch("documents.tasks.extract_graph_entities") as extract:
        result = extract_document_graph.run(document.id, [chunk.id])

    assert result["skipped"] == "archived_or_missing"
    extract.assert_not_called()


@pytest.mark.django_db
def test_indexing_queues_graph_extraction(
    django_capture_on_commit_callbacks,
):
    user = UserFactory()
    document, chunk = build_document(user, status="Processing", version=1)

    with patch(
        "documents.tasks.generate_embeddings",
        side_effect=fake_embeddings,
    ), patch(
        "documents.tasks.extract_document_graph.delay",
    ) as delay:
        with django_capture_on_commit_callbacks(execute=True):
            generate_embedding_batch.run(document.id, [chunk.id])

    delay.assert_called_once_with(document.id, [chunk.id])


@pytest.mark.django_db
def test_cleanup_task_is_scoped_and_forwards_chunk_ids():
    with patch(
        "documents.tasks.cleanup_graph_document",
        return_value={"orphans_deleted": 1},
    ) as cleanup:
        result = cleanup_document_graph_task.run(3, 4, 55, [10, 11])

    assert result["orphans_deleted"] == 1
    cleanup.assert_called_once_with(
        tenant_id=3,
        department_id=4,
        document_id=55,
        chunk_ids=[10, 11],
    )


@pytest.mark.django_db
def test_archiving_a_version_queues_graph_cleanup(
    django_capture_on_commit_callbacks,
):
    user = UserFactory()
    old, old_chunk = build_document(user, status="Archived", version=1)
    new, new_chunk = build_document(
        user, status="Indexed", version=2, parent=old,
    )
    Embedding.objects.create(
        chunk=new_chunk,
        embedding_vector=[0.0] * 384,
        model_name="test",
    )
    Embedding.objects.create(
        chunk=old_chunk,
        embedding_vector=[0.0] * 384,
        model_name="test",
    )

    with patch(
        "documents.tasks.cleanup_document_graph_task.delay",
    ) as delay:
        with django_capture_on_commit_callbacks(execute=True):
            cleanup_superseded_document.run(new.id)

    delay.assert_called_once_with(
        old.tenant_id,
        old.department_id,
        old.id,
        [old_chunk.id],
    )
