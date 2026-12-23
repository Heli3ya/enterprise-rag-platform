"""DKH-11 — Domain Glossary & Query Expansion (subtasks 1 and 2)."""

import csv
import io
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError
from rest_framework.test import APIClient

from api.glossary import parse_glossary_file, parse_synonyms
from api.models import DomainGlossary
from api.services import (
    expand_query_for_user,
    generate_rag_answer,
    hybrid_search,
)
from tests.factories import AdminFactory, TenantFactory, UserFactory


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _csv_upload(rows, name="glossary.csv"):
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=["term", "synonyms", "definition", "department_id"],
    )
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return SimpleUploadedFile(
        name,
        buffer.getvalue().encode("utf-8-sig"),
        content_type="text/csv",
    )


# --- Subtask 1: model and CRUD / bulk import API ------------------------


@pytest.mark.django_db
def test_glossary_crud_is_admin_only_and_tenant_scoped():
    admin = AdminFactory()
    member = UserFactory(tenant=admin.tenant, department=admin.department)
    other_tenant_admin = AdminFactory()

    client = _client(admin)
    response = client.post(
        "/api/glossary/",
        {
            "term": "مدیریت پروژه",
            "synonyms": "PMC,PM",
            "definition": "فرآیند کنترل پروژه",
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    entry = response.data
    assert entry["tenant_id"] == admin.tenant_id
    assert entry["department_id"] is None
    assert entry["synonyms"] == ["PMC", "PM"]

    with patch("api.glossary_views.invalidate_glossary_cache") as invalidate:
        detail = client.patch(
            f"/api/glossary/{entry['id']}/",
            {"definition": "تعریف به‌روزرسانی‌شده"},
            format="json",
        )
        assert detail.status_code == 200
        assert detail.data["definition"] == "تعریف به‌روزرسانی‌شده"
        invalidate.assert_called_once_with(admin.tenant_id)

    # A Member cannot use the glossary API.
    assert _client(member).get("/api/glossary/").status_code == 403
    assert _client(member).post("/api/glossary/", {"term": "X"}).status_code == 403

    # Another organization cannot see or edit the entry.
    foreign = _client(other_tenant_admin)
    assert foreign.get("/api/glossary/").data["count"] == 0
    assert foreign.get(f"/api/glossary/{entry['id']}/").status_code == 404
    assert foreign.patch(
        f"/api/glossary/{entry['id']}/",
        {"definition": "تغییر غیرمجاز"},
        format="json",
    ).status_code == 404
    assert foreign.delete(f"/api/glossary/{entry['id']}/").status_code == 404

    assert client.delete(f"/api/glossary/{entry['id']}/").status_code == 204
    assert DomainGlossary.objects.filter(pk=entry["id"]).exists() is False


@pytest.mark.django_db
def test_glossary_rejects_foreign_department_and_duplicate_terms():
    admin = AdminFactory()
    other_tenant = TenantFactory()
    from tests.factories import DepartmentFactory

    foreign_dept = DepartmentFactory(tenant=other_tenant)
    client = _client(admin)

    response = client.post(
        "/api/glossary/",
        {
            "term": "PMC",
            "department_id": foreign_dept.id,
            "synonyms": ["مدیریت پروژه"],
        },
        format="json",
    )
    assert response.status_code == 400
    assert "organization" in response.data["error"]

    assert client.post(
        "/api/glossary/",
        {"term": "PMC", "synonyms": ["A"]},
        format="json",
    ).status_code == 201
    assert client.post(
        "/api/glossary/",
        {"term": "PMC", "synonyms": ["B"]},
        format="json",
    ).status_code == 409


@pytest.mark.django_db
def test_glossary_list_search_and_department_scope():
    admin = AdminFactory()
    from tests.factories import DepartmentFactory

    dept = DepartmentFactory(tenant=admin.tenant)
    DomainGlossary.objects.create(
        tenant=admin.tenant,
        term="مدیریت پروژه",
        synonyms=["PMC"],
        definition="کنترل پروژه",
    )
    DomainGlossary.objects.create(
        tenant=admin.tenant,
        department=dept,
        term="قرارداد استخدام",
        synonyms=["HRC"],
        definition="قرارداد منابع انسانی",
    )

    client = _client(admin)
    all_rows = client.get("/api/glossary/")
    assert all_rows.data["count"] == 2

    searched = client.get("/api/glossary/?search=PMC")
    assert searched.data["count"] == 1
    assert searched.data["results"][0]["term"] == "مدیریت پروژه"

    scoped = client.get(f"/api/glossary/?department_id={dept.id}")
    assert scoped.data["count"] == 1
    assert scoped.data["results"][0]["term"] == "قرارداد استخدام"


@pytest.mark.django_db
def test_glossary_model_unique_constraint_for_org_wide_terms():
    admin = AdminFactory()
    DomainGlossary.objects.create(tenant=admin.tenant, term="PMC")

    with pytest.raises(IntegrityError):
        DomainGlossary.objects.create(tenant=admin.tenant, term="PMC")


def test_parse_synonyms_accepts_persian_and_english_separators():
    assert parse_synonyms("PMC، PM;مديريت") == ["PMC", "PM", "مديريت"]
    assert parse_synonyms(["PMC", "PMC", "PM"]) == ["PMC", "PM"]


@pytest.mark.django_db
def test_bulk_csv_import_creates_and_updates_without_touching_other_tenants():
    admin = AdminFactory()
    other_admin = AdminFactory()
    DomainGlossary.objects.create(
        tenant=other_admin.tenant,
        term="PMC",
        synonyms=["OTHER"],
        definition="تعریف سازمان دیگه",
    )

    client = _client(admin)
    with patch("api.glossary_views.invalidate_glossary_cache") as invalidate:
        upload = _csv_upload(
            [
                {
                    "term": "مدیریت پروژه",
                    "synonyms": "PMC، PM",
                    "definition": "تعریف اول",
                    "department_id": "",
                },
                {
                    "term": "حسابداری",
                    "synonyms": "FIN",
                    "definition": "تعریف مالی",
                    "department_id": "",
                },
                {
                    "term": "",
                    "synonyms": "BAD",
                    "definition": "",
                    "department_id": "",
                },
            ]
        )
        response = client.post(
            "/api/glossary/import/",
            {"file": upload},
            format="multipart",
        )

    assert response.status_code == 200, response.data
    assert response.data["created"] == 2
    assert response.data["updated"] == 0
    assert response.data["skipped"] == 1
    assert response.data["errors"][0]["row"] == 4
    invalidate.assert_called_once_with(admin.tenant_id)

    # Re-importing the same term updates it instead of duplicating.
    second = client.post(
        "/api/glossary/import/",
        {
            "file": _csv_upload(
                [
                    {
                        "term": "مدیریت پروژه",
                        "synonyms": "PMC2",
                        "definition": "تعریف دوم",
                        "department_id": "",
                    }
                ]
            )
        },
        format="multipart",
    )
    assert second.data["created"] == 0
    assert second.data["updated"] == 1
    assert DomainGlossary.objects.get(
        tenant=admin.tenant, term="مدیریت پروژه"
    ).definition == "تعریف دوم"

    # The other organization's identical abbreviation is untouched.
    assert DomainGlossary.objects.get(
        tenant=other_admin.tenant, term="PMC"
    ).synonyms == ["OTHER"]


@pytest.mark.django_db
def test_bulk_excel_import_and_invalid_file_handling():
    admin = AdminFactory()
    client = _client(admin)

    imported = pytest.importorskip("openpyxl")
    workbook = imported.Workbook()
    sheet = workbook.active
    sheet.append(["term", "synonyms", "definition"])
    sheet.append(["بیمه تامین اجتماعی", "SSO;تامین", "پوشش بیمه‌ای کارکنان"])
    buffer = io.BytesIO()
    workbook.save(buffer)

    response = client.post(
        "/api/glossary/import/",
        {
            "file": SimpleUploadedFile(
                "terms.xlsx",
                buffer.getvalue(),
                content_type=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
            )
        },
        format="multipart",
    )
    assert response.status_code == 200, response.data
    assert response.data["created"] == 1
    assert DomainGlossary.objects.get(
        tenant=admin.tenant, term="بیمه تامین اجتماعی"
    ).synonyms == ["SSO", "تامین"]

    bad = client.post(
        "/api/glossary/import/",
        {
            "file": SimpleUploadedFile(
                "notes.txt", b"term,synonyms\nPMC,PM\n", content_type="text/plain"
            )
        },
        format="multipart",
    )
    assert bad.status_code == 400
    assert "CSV" in bad.data["error"]

    assert client.post(
        "/api/glossary/import/",
        {"file": SimpleUploadedFile("empty.csv", b"", content_type="text/csv")},
        format="multipart",
    ).status_code == 400


# --- Subtask 2: query expansion wiring in Django retrieval --------------


@pytest.mark.django_db
def test_expand_query_for_user_passes_only_the_callers_scope():
    admin = AdminFactory()
    with patch("api.services.ai_service_post") as post:
        response = MagicMock()
        response.json.return_value = {
            "original_query": "PMC چیست؟",
            "expanded_query": "PMC چیست؟ مدیریت پروژه",
            "expansion_terms": ["مدیریت پروژه"],
            "definitions": ["مدیریت پروژه: فرآیند کنترل پروژه"],
            "matched_terms": [{"term": "مدیریت پروژه", "matched_synonym": "PMC"}],
            "applied": True,
        }
        post.return_value = response

        result = expand_query_for_user("PMC چیست؟", user=admin)

    assert result["applied"] is True
    assert result["expanded_query"] == "PMC چیست؟ مدیریت پروژه"
    post.assert_called_once_with(
        "/api/glossary/expand/",
        json={
            "query": "PMC چیست؟",
            "tenant_id": admin.tenant_id,
            "department_id": admin.department_id,
        },
    )


@pytest.mark.django_db
def test_hybrid_search_uses_expanded_query_for_semantic_keyword_and_rerank():
    user = UserFactory()

    def fake_semantic(query, limit=5, user=None):
        return [MagicMock(chunk_id=99, distance=0.1)]

    def fake_keyword(query, limit=5, user=None):
        row = MagicMock()
        row.id = 99
        row.rank = 0.5
        return [row]

    with (
        patch(
            "api.services.expand_query_for_user",
            return_value={
                "original_query": "PMC",
                "expanded_query": "PMC مدیریت پروژه",
                "expansion_terms": ["مدیریت پروژه"],
                "definitions": [],
                "matched_terms": [],
                "applied": True,
            },
        ),
        patch("api.services.semantic_search", side_effect=fake_semantic) as semantic,
        patch("api.services.keyword_search", side_effect=fake_keyword) as keyword,
        patch(
            "api.services.rerank_results",
            return_value=[
                {
                    "chunk_id": 99,
                    "score": 1.0,
                    "content": "مدیریت پروژه شامل برنامه‌ریزی و کنترل است",
                    "result": MagicMock(),
                    "semantic_similarity": 0.9,
                    "rerank_score": 7.0,
                }
            ],
        ) as rerank,
    ):
        results = hybrid_search("PMC", user=user)

    assert len(results) == 1
    assert results[0]["chunk_id"] == 99
    assert semantic.call_args_list[0].args[0] == "PMC مدیریت پروژه"
    assert keyword.call_args_list[0].args[0] == "PMC مدیریت پروژه"
    assert keyword.call_args_list[1].args[0] == "مدیریت پروژه"
    assert rerank.call_args.args[0] == "PMC مدیریت پروژه"


@pytest.mark.django_db
def test_rag_answer_injects_definitions_and_reports_expansion():
    user = UserFactory()
    llm_response = MagicMock()
    llm_response.json.return_value = {"answer": "مدیریت پروژه [99]."}

    with (
        patch("api.services.department_has_searchable_content", return_value=True),
        patch(
            "api.services.expand_query_for_user",
            return_value={
                "original_query": "PMC",
                "expanded_query": "PMC مدیریت پروژه",
                "expansion_terms": ["مدیریت پروژه"],
                "definitions": ["مدیریت پروژه: فرآیند کنترل پروژه"],
                "matched_terms": [{"term": "مدیریت پروژه"}],
                "applied": True,
            },
        ),
        patch(
            "api.services.hybrid_search",
            return_value=[
                {
                    "chunk_id": 99,
                    "content": "مدیریت پروژه شامل کنترل پیشرفت است",
                    "result": MagicMock(),
                    "rerank_score": 8.0,
                }
            ],
        ),
        patch("api.services.ai_service_post", return_value=llm_response) as post,
        patch("api.services.build_citations", return_value=[]),
    ):
        result = generate_rag_answer("PMC", user=user, use_graph=False)

    llm_call = post.call_args
    assert llm_call.args[0] == "/api/llm/"
    assert llm_call.kwargs["json"]["definitions"] == [
        "مدیریت پروژه: فرآیند کنترل پروژه"
    ]
    assert "PMC مدیریت پروژه" in llm_call.kwargs["json"]["prompt"]
    assert result["glossary_expansion"]["applied"] is True
