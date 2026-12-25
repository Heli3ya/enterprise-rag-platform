"""
DKH-13 subtask 3 — graph isolation against the real PostgreSQL schema.

The AI-service tests (``ai_service/test_graph_isolation_security.py``) prove
the Cypher/SQL contract with doubles. These tests execute the same scoped
queries against the real Django test database with rows from two tenants
and two departments, so a missing WHERE predicate or a scope mix-up would
return a foreign row and fail the test.

Covered boundaries:

* community summaries (Global Search source) between departments of the
  same tenant and between tenants;
* chunk/document lookup used by Local Search and by the evaluation-time
  GraphRAG mirror (archived documents and inactive chunks excluded);
* Django's ``_graph_candidates`` re-check of AI-service evidence, which is
  the last line of defence before a chunk enters the prompt;
* ``graph_retrieve`` always sending the authenticated user's own scope.
"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.db import connection

from api.services import (
    _graph_candidates,
    graph_retrieve,
    unified_retrieve,
)
from documents.models import GraphCommunitySummary
from tests.factories import (
    DepartmentFactory,
    DocumentChunkFactory,
    DocumentFactory,
    TenantFactory,
    UserFactory,
)


AI_SERVICE_DIR = Path(__file__).resolve().parents[1] / "ai_service"
if str(AI_SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(AI_SERVICE_DIR))

import global_graph_search as ggs  # noqa: E402
from evaluation.graph_retrieval import _scoped_chunk_rows  # noqa: E402


VECTOR = [0.01] * 384


class DjangoConnectionAdapter:
    """Expose the test transaction's connection as a DB-API connection."""

    def __init__(self, db_connection):
        self._connection = db_connection

    def cursor(self):
        return self._connection.cursor()


def search_communities(tenant_id, department_id, limit=5):
    adapter = DjangoConnectionAdapter(connection)
    with (
        patch.object(ggs, "get_db_connection", return_value=adapter),
        patch.object(ggs, "release_db_connection"),
    ):
        return ggs.search_communities(VECTOR, tenant_id, department_id, limit=limit)


def _as_list(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def make_scope(tenant_name, department_name):
    tenant = TenantFactory(name=tenant_name)
    department = DepartmentFactory(tenant=tenant, name=department_name)
    user = UserFactory(department=department, tenant=tenant)
    return tenant, department, user


def make_community(tenant, department, community_id, title, document_ids):
    return GraphCommunitySummary.objects.create(
        tenant=tenant,
        department=department,
        community_id=community_id,
        level=0,
        title=title,
        summary_fa=f"خلاصه {title}",
        key_points=[f"نکته {title}"],
        source_documents=document_ids,
        summary_vector=VECTOR,
    )


def make_indexed_document(user, title, content):
    document = DocumentFactory(
        uploaded_by=user,
        department=user.department,
        tenant=user.tenant,
        title=title,
        status="Indexed",
    )
    chunk = DocumentChunkFactory(
        document=document,
        content=content,
        chunk_index=0,
        is_active=True,
    )
    return document, chunk


def identity_rerank(query, results):
    return [
        {**item, "rerank_score": float(len(results) - index)}
        for index, item in enumerate(results)
    ]


@pytest.mark.django_db
def test_community_search_never_returns_another_department_or_tenant():
    tenant_a, dept_a1, _user_a1 = make_scope("سازمان الف", "دپارتمان یک")
    dept_a2 = DepartmentFactory(tenant=tenant_a, name="دپارتمان دو")
    tenant_b, dept_b1, _user_b1 = make_scope("سازمان ب", "دپارتمان یک")

    # The same community_id string exists in every scope: uniqueness is
    # composite, and the search must still pick exactly one scope's row.
    shared_id = "L0:C00"
    make_community(tenant_a, dept_a1, shared_id, "قراردادهای الف-یک", [11])
    make_community(tenant_a, dept_a2, shared_id, "قراردادهای الف-دو", [21])
    make_community(tenant_b, dept_b1, shared_id, "قراردادهای ب-یک", [31])

    rows_a1 = search_communities(tenant_a.id, dept_a1.id)
    rows_a2 = search_communities(tenant_a.id, dept_a2.id)
    rows_b1 = search_communities(tenant_b.id, dept_b1.id)

    assert [row["title"] for row in rows_a1] == ["قراردادهای الف-یک"]
    assert [_as_list(row["source_documents"]) for row in rows_a1] == [[11]]
    assert [row["title"] for row in rows_a2] == ["قراردادهای الف-دو"]
    assert [row["title"] for row in rows_b1] == ["قراردادهای ب-یک"]

    # A scope pair that does not exist (tenant B + tenant A's department id)
    # must return nothing rather than matching on department_id alone.
    assert search_communities(tenant_b.id, dept_a1.id) == []


@pytest.mark.django_db
def test_scoped_chunk_rows_block_other_department_other_tenant_and_stale_data():
    tenant_a, dept_a1, user_a1 = make_scope("سازمان الف", "دپارتمان یک")
    dept_a2 = DepartmentFactory(tenant=tenant_a, name="دپارتمان دو")
    user_a2 = UserFactory(department=dept_a2, tenant=tenant_a)
    _tenant_b, _dept_b1, user_b1 = make_scope("سازمان ب", "دپارتمان یک")

    doc_a1, chunk_a1 = make_indexed_document(user_a1, "سند الف-یک", "متن الف یک")
    doc_a2, chunk_a2 = make_indexed_document(user_a2, "سند الف-دو", "متن الف دو")
    doc_b1, chunk_b1 = make_indexed_document(user_b1, "سند ب-یک", "متن ب یک")

    archived_doc = DocumentFactory(
        uploaded_by=user_a1,
        department=user_a1.department,
        tenant=user_a1.tenant,
        title="سند بایگانی‌شده",
        status="Archived",
    )
    archived_chunk = DocumentChunkFactory(
        document=archived_doc, content="متن بایگانی", chunk_index=0, is_active=True
    )
    inactive_chunk = DocumentChunkFactory(
        document=doc_a1, content="متن غیرفعال", chunk_index=1, is_active=False
    )

    all_chunks = [
        chunk_a1.id,
        chunk_a2.id,
        chunk_b1.id,
        archived_chunk.id,
        inactive_chunk.id,
    ]
    all_documents = [doc_a1.id, doc_a2.id, doc_b1.id, archived_doc.id]

    rows = _scoped_chunk_rows(
        connection,
        tenant_a.id,
        [dept_a1.id],
        chunk_ids=all_chunks,
        document_ids=all_documents,
    )

    assert [row["id"] for row in rows] == [chunk_a1.id]
    assert rows[0]["document_id"] == doc_a1.id

    # Adding the second department of the same tenant widens only within
    # that tenant; tenant B and stale rows stay excluded.
    rows = _scoped_chunk_rows(
        connection,
        tenant_a.id,
        [dept_a1.id, dept_a2.id],
        chunk_ids=all_chunks,
        document_ids=all_documents,
    )

    assert {row["id"] for row in rows} == {chunk_a1.id, chunk_a2.id}


@pytest.mark.django_db
def test_graph_candidates_discard_foreign_chunks_and_documents():
    tenant_a, dept_a1, user_a1 = make_scope("سازمان الف", "دپارتمان یک")
    dept_a2 = DepartmentFactory(tenant=tenant_a, name="دپارتمان دو")
    user_a2 = UserFactory(department=dept_a2, tenant=tenant_a)
    _tenant_b, _dept_b1, user_b1 = make_scope("سازمان ب", "دپارتمان یک")

    _own_doc, own_chunk = make_indexed_document(
        user_a1, "سند خودی", "محتوای سند خودی"
    )
    _other_dept_doc, other_dept_chunk = make_indexed_document(
        user_a2, "سند دپارتمان دیگر", "محتوای محرمانه دپارتمان دو"
    )
    _other_tenant_doc, other_tenant_chunk = make_indexed_document(
        user_b1, "سند سازمان دیگر", "محتوای محرمانه سازمان ب"
    )

    local_payload = {
        "route": "local_graph",
        "fallback": False,
        "chunk_ids": [
            own_chunk.id,
            other_dept_chunk.id,
            other_tenant_chunk.id,
        ],
        "document_ids": [],
        "contexts": [],
        "trace": {},
    }
    candidates = _graph_candidates(local_payload, user_a1)
    assert [item["chunk_id"] for item in candidates] == [own_chunk.id]

    # A payload made only of foreign ids yields no candidate at all.
    foreign_payload = {
        "route": "local_graph",
        "fallback": False,
        "chunk_ids": [other_dept_chunk.id, other_tenant_chunk.id],
        "document_ids": [],
        "contexts": [],
        "trace": {},
    }
    assert _graph_candidates(foreign_payload, user_a1) == []

    global_payload = {
        "route": "global_graph",
        "fallback": False,
        "chunk_ids": [],
        "document_ids": [],
        "contexts": [
            {
                "text": "جامعه خودی",
                "document_ids": [own_chunk.document_id],
            },
            {
                "text": "جامعه دپارتمان دیگر",
                "document_ids": [other_dept_chunk.document_id],
            },
            {
                "text": "جامعه سازمان دیگر",
                "document_ids": [other_tenant_chunk.document_id],
            },
        ],
        "trace": {},
    }
    candidates = _graph_candidates(global_payload, user_a1)
    assert [item["chunk_id"] for item in candidates] == [own_chunk.id]
    assert "جامعه خودی" in candidates[0]["content"]
    assert "محرمانه" not in candidates[0]["content"]


@pytest.mark.django_db
def test_unified_retrieve_never_lets_foreign_graph_evidence_into_the_prompt():
    tenant_a, dept_a1, user_a1 = make_scope("سازمان الف", "دپارتمان یک")
    dept_a2 = DepartmentFactory(tenant=tenant_a, name="دپارتمان دو")
    user_a2 = UserFactory(department=dept_a2, tenant=tenant_a)
    _tenant_b, _dept_b1, user_b1 = make_scope("سازمان ب", "دپارتمان یک")

    _own_doc, own_chunk = make_indexed_document(
        user_a1, "سند خودی", "پاسخ صحیح در دپارتمان خودی است"
    )
    _other_dept_doc, other_dept_chunk = make_indexed_document(
        user_a2, "سند محرمانه دپارتمان دو", "راز دپارتمان دو"
    )
    _other_tenant_doc, other_tenant_chunk = make_indexed_document(
        user_b1, "سند محرمانه سازمان ب", "راز سازمان ب"
    )

    compromised_payload = {
        "route": "local_graph",
        "fallback": False,
        "chunk_ids": [
            own_chunk.id,
            other_dept_chunk.id,
            other_tenant_chunk.id,
        ],
        "document_ids": [],
        "contexts": [],
        "trace": {"route": "local_graph", "entities": [], "relationships": []},
    }

    with (
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=compromised_payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
    ):
        results, trace = unified_retrieve(
            "پاسخ صحیح کجاست؟",
            user=user_a1,
            expanded_query="پاسخ صحیح کجاست؟",
            expansion_terms=[],
        )

    assert [item["chunk_id"] for item in results] == [own_chunk.id]
    assert [item["chunk_id"] for item in trace["chunks_used"]] == [own_chunk.id]
    for item in results:
        assert "راز" not in item["content"]


@pytest.mark.django_db
def test_graph_retrieve_always_sends_the_authenticated_users_scope():
    user = UserFactory()

    response = Mock()
    response.json.return_value = {
        "route": "local_graph",
        "chunk_ids": [],
        "document_ids": [],
        "contexts": [],
        "trace": {"route": "local_graph", "entities": [], "relationships": []},
        "fallback": False,
    }

    with patch("api.services.ai_service_post", return_value=response) as post:
        graph_retrieve("سوال کاربر", user=user, limit=5)

    assert post.call_args.args[0] == "/api/graph/retrieve/"
    sent = post.call_args.kwargs["json"]
    assert sent["tenant_id"] == user.tenant_id
    assert sent["department_id"] == user.department_id
    assert set(sent) == {"query", "tenant_id", "department_id", "limit"}

    # A user without a department never reaches the graph service at all.
    with (
        patch("api.services.get_user_department_id", return_value=None),
        patch("api.services.ai_service_post") as post,
    ):
        payload = graph_retrieve("سوال بدون دپارتمان", user=user)

    post.assert_not_called()
    assert payload["fallback"] is True
    assert payload["error"] == "no_department"
    assert payload["chunk_ids"] == []
    assert payload["document_ids"] == []
