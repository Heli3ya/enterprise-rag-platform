"""
Community Detection & Summarization — pgvector storage and incremental beat.

The AI service is mocked: these tests verify that the Django side stores
only scoped, 384-dimensional rows, purges stale communities, and enqueues
rebuilds only when a department's document set actually changed.
"""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from documents.models import (
    Document,
    GraphCommunityRebuildState,
    GraphCommunitySummary,
)
from documents.tasks import (
    community_source_signature,
    rebuild_department_communities,
    schedule_community_rebuilds,
)
from tests.factories import DocumentFactory, UserFactory


VECTOR = [0.01] * 384


def ai_payload(tenant_id, department_id):
    root_id = f"{tenant_id}:{department_id}:L0:C00"
    leaf_id = f"{tenant_id}:{department_id}:L1:C00"

    return {
        "tenant_id": tenant_id,
        "department_id": department_id,
        "hierarchy": {
            "levels": [
                [
                    {
                        "community_id": root_id,
                        "level": 0,
                        "parent_id": "",
                        "members": ["a", "b"],
                        "size": 2,
                        "score": 1.0,
                    }
                ],
                [
                    {
                        "community_id": leaf_id,
                        "level": 1,
                        "parent_id": root_id,
                        "members": ["a"],
                        "size": 1,
                        "score": 0.8,
                    }
                ],
            ],
            "node_assignments": {"a": [root_id, leaf_id], "b": [root_id]},
        },
        "summaries": [
            {
                "community_id": root_id,
                "title": "قراردادها",
                "summary_fa": "خلاصه فارسی معتبر",
                "summary_en": "Valid English summary",
                "key_points": ["نکته"],
                "source_documents": [11],
                "embedding": VECTOR,
            },
            {
                "community_id": leaf_id,
                "title": "شرکت آریا",
                "summary_fa": "خلاصه فارسی دوم",
                "summary_en": "Second English summary",
                "key_points": ["نکته دوم"],
                "source_documents": [11, 12],
                "embedding": [0.02] * 384,
            },
        ],
        "error": None,
    }


@pytest.mark.django_db
def test_rebuild_persists_scoped_summaries_and_vectors():
    user = UserFactory()
    payload = ai_payload(user.tenant_id, user.department_id)

    with patch(
        "documents.tasks.rebuild_department_communities_api", return_value=payload
    ) as call:
        result = rebuild_department_communities.run(
            user.tenant_id, user.department_id
        )

    assert result["communities_written"] == 2
    assert call.call_args.kwargs == {
        "tenant_id": user.tenant_id,
        "department_id": user.department_id,
    }

    rows = GraphCommunitySummary.objects.filter(
        tenant_id=user.tenant_id, department_id=user.department_id
    )
    assert rows.count() == 2

    leaf = rows.get(level=1)
    assert leaf.parent_community_id.startswith(f"{user.tenant_id}:{user.department_id}:L0")
    assert leaf.summary_fa == "خلاصه فارسی دوم"
    assert leaf.source_documents == [11, 12]
    assert len(leaf.summary_vector) == 384

    state = GraphCommunityRebuildState.objects.get(
        tenant_id=user.tenant_id, department_id=user.department_id
    )
    assert state.source_signature == result["signature"]
    assert state.last_rebuilt_at is not None


@pytest.mark.django_db
def test_rebuild_purges_stale_community_rows():
    user = UserFactory()
    stale_id = f"{user.tenant_id}:{user.department_id}:L1:C99"
    GraphCommunitySummary.objects.create(
        tenant_id=user.tenant_id,
        department_id=user.department_id,
        community_id=stale_id,
        summary_vector=VECTOR,
    )

    with patch(
        "documents.tasks.rebuild_department_communities_api",
        return_value=ai_payload(user.tenant_id, user.department_id),
    ):
        rebuild_department_communities.run(user.tenant_id, user.department_id)

    assert not GraphCommunitySummary.objects.filter(community_id=stale_id).exists()


@pytest.mark.django_db
def test_signature_tracks_live_document_set():
    user = UserFactory()
    document = DocumentFactory(
        uploaded_by=user,
        department=user.department,
        tenant=user.tenant,
        status="Indexed",
    )
    before = community_source_signature(user.tenant_id, user.department_id)

    Document.objects.filter(id=document.id).update(status="Archived")
    after = community_source_signature(user.tenant_id, user.department_id)

    assert before != after


@pytest.mark.django_db
def test_beat_enqueues_only_changed_scopes():
    user = UserFactory()
    DocumentFactory(
        uploaded_by=user,
        department=user.department,
        tenant=user.tenant,
        status="Indexed",
    )

    with patch.object(
        rebuild_department_communities, "delay"
    ) as delay:
        first = schedule_community_rebuilds.run()
        assert first["enqueued"] == 1
        delay.assert_called_once_with(user.tenant_id, user.department_id)

    with patch.object(
        rebuild_department_communities, "delay"
    ) as delay:
        second = schedule_community_rebuilds.run()
        assert second["enqueued"] == 0
        delay.assert_not_called()


@pytest.mark.django_db
def test_community_search_isolated_between_departments():
    user = UserFactory()
    other = UserFactory()

    for owner in (user, other):
        GraphCommunitySummary.objects.create(
            tenant_id=owner.tenant_id,
            department_id=owner.department_id,
            community_id=f"{owner.tenant_id}:{owner.department_id}:L1:C00",
            level=1,
            title="قابل جستوجو",
            summary_fa="خلاصه",
            summary_en="summary",
            summary_vector=VECTOR,
        )

    client = APIClient()
    client.force_authenticate(user=user)

    with patch(
        "documents.views.generate_query_embedding", return_value=VECTOR
    ):
        response = client.post(
            "/api/documents/community-summaries/search/",
            {"query": "قرارداد"},
            format="json",
        )

    assert response.status_code == 200
    rows = response.data["results"]
    assert len(rows) == 1
    assert rows[0]["community_id"].startswith(
        f"{user.tenant_id}:{user.department_id}:"
    )
    assert "similarity" in rows[0]

    listed = client.get("/api/documents/community-summaries/")
    assert listed.status_code == 200
    assert listed.data["count"] == 1
