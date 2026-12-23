"""
DKH-10 — Hybrid GraphRAG retrieval.

Subtask 4 integration tests. The AI service is mocked at the boundary:
these tests verify that Django fuses graph evidence with hybrid results,
reranks one combined pool, re-checks tenant/department ownership, returns
citations to two distinct documents, and exposes the graph reasoning trace
on POST /api/chat/ask/.
"""

from unittest.mock import Mock, patch

import pytest
from rest_framework.test import APIClient

from api.services import (
    build_citations,
    generate_rag_answer,
    graph_retrieve,
    unified_retrieve,
)
from tests.factories import (
    DocumentChunkFactory,
    DocumentFactory,
    UserFactory,
)


def make_document(user, title, content, chunk_index=0):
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
        chunk_index=chunk_index,
        is_active=True,
    )
    return document, chunk


def local_payload(chunk_ids, document_ids, *, route="local_graph"):
    return {
        "route": route,
        "trace": {
            "route": route,
            "router": {"route": route, "confidence": 0.85},
            "entities": [
                {
                    "key": "1:2:Organization:شرکت آریا",
                    "name": "شرکت آریا",
                    "kind": "Organization",
                    "document_ids": document_ids,
                    "chunk_ids": chunk_ids,
                }
            ],
            "relationships": [
                {
                    "source": "1:2:Organization:شرکت آریا",
                    "type": "RELATED_TO",
                    "target": "1:2:Project:پروژه الف",
                    "document_id": document_ids[-1],
                }
            ],
            "communities": [],
        },
        "chunk_ids": chunk_ids,
        "document_ids": document_ids,
        "contexts": [],
        "fallback": False,
        "error": None,
    }


def identity_rerank(query, results):
    """Deterministic stand-in for the cross-encoder."""

    ranked = []
    for index, item in enumerate(results):
        ranked.append({**item, "rerank_score": float(len(results) - index)})
    return ranked


@pytest.mark.django_db
def test_graph_and_hybrid_candidates_are_fused_and_reranked():
    user = UserFactory()
    _doc_a, chunk_a = make_document(user, "قرارداد", "مسئول قراردادشرکت آریا است")
    _doc_b, chunk_b = make_document(user, "پروژه", "پروژه الف وابسته به قرارداد است")

    payload = local_payload(
        [chunk_a.id, chunk_b.id],
        [chunk_a.document_id, chunk_b.document_id],
    )

    with (
        patch("api.services.hybrid_search", return_value=[]) as hybrid,
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank) as rerank,
    ):
        results, trace = unified_retrieve("ارتباط قرارداد و پروژه", user=user)

    hybrid.assert_called_once()
    rerank.assert_called_once()
    assert {item["chunk_id"] for item in results} == {chunk_a.id, chunk_b.id}
    assert trace["route"] == "local_graph"
    assert trace["entities"][0]["name"] == "شرکت آریا"
    assert trace["relationships"][0]["type"] == "RELATED_TO"
    assert {item["chunk_id"] for item in trace["chunks_used"]} == {
        chunk_a.id,
        chunk_b.id,
    }


@pytest.mark.django_db
def test_foreign_department_chunks_never_enter_the_retrieval_path():
    user = UserFactory()
    other = UserFactory()
    _doc, own_chunk = make_document(user, "سند داخلی", "داده مجاز")
    _foreign_doc, foreign_chunk = make_document(other, "سند بیگانه", "داده محرمانه")

    payload = local_payload(
        [own_chunk.id, foreign_chunk.id],
        [own_chunk.document_id, foreign_chunk.document_id],
    )

    with (
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
    ):
        results, _trace = unified_retrieve("داده مجاز", user=user)

    assert [item["chunk_id"] for item in results] == [own_chunk.id]
    assert build_citations([foreign_chunk.id], user=user) == []


@pytest.mark.django_db
def test_global_route_maps_community_summaries_to_citable_chunks():
    user = UserFactory()
    doc_a, chunk_a = make_document(user, "قرارداد", "متن قرارداد")
    doc_b, chunk_b = make_document(user, "پروژه", "متن پروژه")

    payload = {
        "route": "global_graph",
        "trace": {
            "route": "global_graph",
            "router": {"route": "global_graph", "confidence": 0.85},
            "entities": [],
            "relationships": [],
            "communities": [
                {
                    "community_id": "1:2:L1:C00",
                    "title": "قراردادها و پروژهها",
                    "similarity": 0.91,
                    "key_points": ["پروژه الف به قراردادشرکت آریا وابسته است"],
                    "document_ids": [doc_a.id, doc_b.id],
                }
            ],
        },
        "chunk_ids": [],
        "document_ids": [doc_a.id, doc_b.id],
        "contexts": [
            {
                "community_id": "1:2:L1:C00",
                "title": "قراردادها و پروژهها",
                "similarity": 0.91,
                "key_points": ["پروژه الف به قراردادشرکت آریا وابسته است"],
                "document_ids": [doc_a.id, doc_b.id],
                "text": (
                    "جامعه 1:2:L1:C00: قراردادها و پروژهها\n"
                    "- پروژه الف به قراردادشرکت آریا وابسته است\n"
                    f"اسناد مرتبط: {doc_a.id}, {doc_b.id}"
                ),
            }
        ],
        "fallback": False,
    }

    with (
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
    ):
        results, trace = unified_retrieve("خلاصه تمام اسناد", user=user)

    assert {item["chunk_id"] for item in results} == {chunk_a.id, chunk_b.id}
    assert all("جامعه 1:2:L1:C00" in item["content"] for item in results)
    assert trace["route"] == "global_graph"
    assert trace["communities"][0]["community_id"] == "1:2:L1:C00"


@pytest.mark.django_db
def test_global_evidence_survives_the_chunk_calibrated_floor():
    """Community cards are not raw chunks; the cross-encoder floor was
    calibrated on chunks and scores correct Persian summaries too low."""

    user = UserFactory()
    _doc, chunk = make_document(user, "قرارداد", "متن قرارداد")
    payload = {
        "route": "global_graph",
        "trace": {
            "route": "global_graph",
            "entities": [],
            "relationships": [],
            "communities": [{"community_id": "1:2:L0:C00"}],
        },
        "chunk_ids": [],
        "document_ids": [_doc.id],
        "contexts": [
            {
                "text": "جامعه 1:2:L0:C00: خلاصه اسناد",
                "document_ids": [_doc.id],
            }
        ],
        "fallback": False,
    }

    def low_scores(query, results):
        return [{**item, "rerank_score": -5.0} for item in results]

    with (
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=low_scores),
    ):
        results, _trace = unified_retrieve("خلاصه تمام اسناد", user=user)

    assert [item["chunk_id"] for item in results] == [chunk.id]
    assert all(item["rerank_score"] == -5.0 for item in results)


@pytest.mark.django_db
def test_local_graph_evidance_survives_the_chunk_calibrated_floor():
    """A 2-hop graph path is verified provenance, not a standalone chunk.

    The cross-encoder scores the chunk that completes a multi-hop answer
    very low because it never sees the connecting relationship. Dropping
    it by the floor produced a confidently wrong answer that cited only
    one of the two documents.
    """

    user = UserFactory()
    doc_a, chunk_a = make_document(user, "قرارداد آریا", "مسئول قرارداد سارا احمدی است")
    doc_b, chunk_b = make_document(user, "پروژه الف", "پروژه الف وابسته به قرارداد آریا است")
    payload = local_payload([chunk_a.id, chunk_b.id], [doc_a.id, doc_b.id])

    def low_scores(query, results):
        return [{**item, "rerank_score": -5.0} for item in results]

    with (
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=low_scores),
    ):
        results, _trace = unified_retrieve("ارتباط سارا احمدی و پروژه الف", user=user)

    assert {item["chunk_id"] for item in results} == {chunk_a.id, chunk_b.id}
    assert all(item["rerank_score"] == -5.0 for item in results)


@pytest.mark.django_db
def test_answer_cites_both_documents_for_a_multi_hop_question():
    user = UserFactory()
    doc_a, chunk_a = make_document(user, "قرارداد آریا", "شرکت آریا طرف قرارداد است")
    doc_b, chunk_b = make_document(user, "پروژه الف", "پروژه الف بخشی از قرارداد آریا است")
    payload = local_payload(
        [chunk_a.id, chunk_b.id],
        [doc_a.id, doc_b.id],
    )

    response = Mock()
    response.json.return_value = {
        "answer": (
            "پروژه الف به قرارداد شرکت آریا وابسته است "
            f"[{chunk_b.id}] و شرکت آریا طرف قرارداد است [{chunk_a.id}]."
        )
    }

    with (
        patch("api.services.department_has_searchable_content", return_value=True),
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
        patch("api.services.ai_service_post", return_value=response) as post,
    ):
        result = generate_rag_answer(
            "چه ارتباطی بین قرارداد آریا و پروژه الف وجود دارد؟",
            user=user,
            use_graph=True,
        )

    # One LLM call; the extra preprocessing call is the glossary probe.
    assert len([c for c in post.call_args_list if "/api/llm/" in c.args[0]]) == 1
    assert post.call_args.args[0] == "/api/llm/"
    assert {item["document_id"] for item in result["citations"]} == {
        doc_a.id,
        doc_b.id,
    }
    assert result["graph_reasoning"]["route"] == "local_graph"


@pytest.mark.django_db
def test_hallucinated_citation_id_never_resolves_to_another_document():
    """A citation id absent from the prompt must not become a real cite."""

    user = UserFactory()
    _doc, chunk = make_document(user, "سند اصلی", "متن اصلی")
    other_doc, other_chunk = make_document(user, "سند بیربط", "متن بیربط")

    citations = build_citations(
        [chunk.id, other_chunk.id],
        user=user,
        allowed_chunk_ids=[chunk.id],
    )

    assert [item["document_id"] for item in citations] == [_doc.id]
    assert other_doc.id not in [item["document_id"] for item in citations]


@pytest.mark.django_db
def test_unreliable_graph_answer_is_replaced_by_evidence_answer():
    user = UserFactory()
    doc_a, chunk_a = make_document(user, "قرارداد آریا", "مسئول قرارداد سارا احمدی است")
    doc_b, chunk_b = make_document(user, "پروژه الف", "پروژه الف وابسته به قرارداد آریا است")
    payload = local_payload([chunk_a.id, chunk_b.id], [doc_a.id, doc_b.id])

    class Resp:
        def json(self):
            return {"answer": f"- [{chunk_a.id}]"}

    with (
        patch("api.services.department_has_searchable_content", return_value=True),
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
        patch("api.services.ai_service_post", return_value=Resp()),
    ):
        result = generate_rag_answer("ارتباط سارا احمدی و پروژه الف", user=user, use_graph=True)

    assert {item["document_id"] for item in result["citations"]} == {doc_a.id, doc_b.id}
    assert f"[{chunk_a.id}]" in result["answer"]
    assert f"[{chunk_b.id}]" in result["answer"]


@pytest.mark.django_db
def test_contradicting_graph_answer_is_replaced_by_evidence_answer():
    user = UserFactory()
    doc_a, chunk_a = make_document(user, "قرارداد آریا", "مسئول قرارداد سارا احمدی است")
    doc_b, chunk_b = make_document(user, "پروژه الف", "پروژه الف وابسته به قرارداد آریا است")
    payload = local_payload([chunk_a.id, chunk_b.id], [doc_a.id, doc_b.id])

    class Resp:
        def json(self):
            return {"answer": f"ارتباطی ندارند [{chunk_a.id}]، [{chunk_b.id}]"}

    with (
        patch("api.services.department_has_searchable_content", return_value=True),
        patch("api.services.hybrid_search", return_value=[]),
        patch("api.services.graph_retrieve", return_value=payload),
        patch("api.services.rerank_results", side_effect=identity_rerank),
        patch("api.services.ai_service_post", return_value=Resp()),
    ):
        result = generate_rag_answer("ارتباط سارا احمدی و پروژه الف", user=user, use_graph=True)

    assert "ارتباطی ندارند" not in result["answer"]
    assert {item["document_id"] for item in result["citations"]} == {doc_a.id, doc_b.id}


@pytest.mark.django_db
def test_graph_retrieve_carries_the_strict_scope_to_the_service():
    user = UserFactory()
    response = Mock()
    response.json.return_value = {
        "route": "hybrid",
        "trace": {"route": "hybrid"},
        "chunk_ids": [],
        "document_ids": [],
        "contexts": [],
        "fallback": False,
    }

    with patch("api.services.ai_service_post", return_value=response) as post:
        payload = graph_retrieve("مرخصی سالانه", user=user, limit=4)

    assert payload["route"] == "hybrid"
    body = post.call_args.kwargs["json"]
    assert body["tenant_id"] == user.tenant_id
    assert body["department_id"] == user.department_id
    assert body["limit"] == 4


@pytest.mark.django_db
def test_chat_api_emits_the_optional_graph_reasoning_event():
    user = UserFactory()
    client = APIClient()
    client.force_authenticate(user=user)

    def events(*args, **kwargs):
        yield {
            "type": "graph_reasoning",
            "graph_reasoning": {"route": "local_graph", "entities": ["شرکت آریا"]},
        }
        yield {"type": "token", "content": "پاسخ"}
        yield {"type": "citations", "citations": []}
        yield {"type": "done"}

    # The response is lazy: the generator must be consumed while the
    # patch is active, otherwise the real stream runs after teardown.
    with patch("api.views.generate_rag_stream", side_effect=events) as stream:
        response = client.post(
            "/api/chat/ask/",
            {"question": "ارتباط قرارداد و پروژه چیست؟", "conversation_id": "dkh10"},
            format="json",
        )
        assert response.status_code == 200
        body = b"".join(response.streaming_content).decode("utf-8")

    assert "event: graph_reasoning" in body
    assert '"route": "local_graph"' in body
    assert stream.call_args.kwargs["use_graph"] is True
