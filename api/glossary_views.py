"""Admin API for the organization Domain Glossary (DKH-11, subtask 1).

Every view is Admin-only and derives the tenant from the authenticated
JWT. A caller can never read, edit, import or invalidate another
organization's glossary, even by passing an explicit `tenant_id` or a
foreign `department_id` in the body.
"""

from __future__ import annotations

import logging

from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from departments.models import Department

from .glossary import (
    GlossaryImportError,
    MAX_DEFINITION_LENGTH,
    MAX_TERM_LENGTH,
    parse_glossary_file,
    parse_synonyms,
    serialize_glossary,
)
from .pagination import AdminListPagination
from .permissions import IsAdminUser
from .services import invalidate_glossary_cache


logger = logging.getLogger(__name__)


def _invalidate_glossary_cache(tenant_id):
    """Best-effort cache version bump in the AI service."""

    invalidate_glossary_cache(tenant_id)


def _tenant_id(request):
    tenant_id = getattr(request.user, "tenant_id", None)
    if tenant_id is None:
        return None, Response(
            {"error": "Your account is not assigned to an organization."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return int(tenant_id), None


def _resolve_department(request, tenant_id, value):
    """Validate an optional department id, name or blank (org-wide)."""

    if value is None:
        return None, None

    if isinstance(value, bool):
        return None, "Invalid department_id."

    raw = str(value).strip()
    if not raw or raw.lower() in ("null", "none"):
        return None, None

    if raw.isdigit():
        department = Department.objects.filter(
            id=int(raw),
            tenant_id=tenant_id,
        ).first()
        if department is None:
            return None, "Department does not belong to your organization."
        return department.id, None

    department = Department.objects.filter(
        tenant_id=tenant_id,
        name__iexact=raw,
    ).first()
    if department is None:
        return None, "Department does not belong to your organization."
    return department.id, None


def _validate_payload(request, tenant_id, *, partial=False):
    """Return `(data, error_response)` from a JSON create/update body."""

    data = request.data or {}
    if not isinstance(data, dict):
        return None, Response(
            {"error": "A JSON object is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    term = (data.get("term") or "").strip() if "term" in data else None
    if not partial and not term:
        return None, Response(
            {"error": "term is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if term is not None and len(term) > MAX_TERM_LENGTH:
        return None, Response(
            {"error": f"term is too long (max {MAX_TERM_LENGTH})."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    synonyms = None
    if "synonyms" in data or not partial:
        synonyms = parse_synonyms(data.get("synonyms"))

    definition = None
    if "definition" in data or not partial:
        definition = (data.get("definition") or "").strip()
        if len(definition) > MAX_DEFINITION_LENGTH:
            return None, Response(
                {
                    "error": (
                        f"definition is too long (max {MAX_DEFINITION_LENGTH})."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

    department_id = None
    if "department_id" in data:
        department_id, error = _resolve_department(
            request,
            tenant_id,
            data.get("department_id"),
        )
        if error:
            return None, Response(
                {"error": error},
                status=status.HTTP_400_BAD_REQUEST,
            )

    return {
        "term": term,
        "synonyms": synonyms,
        "definition": definition,
        "department_id": department_id,
    }, None


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def glossary_list_create(request):
    """List the caller's glossary entries or create one."""

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    from .models import DomainGlossary

    if request.method == "GET":
        queryset = DomainGlossary.objects.filter(
            tenant_id=tenant_id,
        ).select_related("department")

        dept_param = request.query_params.get("department_id")
        if dept_param is not None and dept_param.strip() != "":
            dept_id, dept_error = _resolve_department(
                request,
                tenant_id,
                dept_param,
            )
            if dept_error:
                return Response(
                    {"error": dept_error},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            queryset = queryset.filter(department_id=dept_id)

        search = (request.query_params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(term__icontains=search)
                | Q(synonyms__icontains=search)
                | Q(definition__icontains=search)
            )

        paginator = AdminListPagination()
        page = paginator.paginate_queryset(
            queryset,
            request,
            view=glossary_list_create,
        )
        return paginator.get_paginated_response(
            [serialize_glossary(entry) for entry in page]
        )

    payload, error = _validate_payload(request, tenant_id)
    if error:
        return error

    try:
        with transaction.atomic():
            entry = DomainGlossary.objects.create(
                tenant_id=tenant_id,
                department_id=payload["department_id"],
                term=payload["term"],
                synonyms=payload["synonyms"],
                definition=payload["definition"],
            )
    except IntegrityError:
        return Response(
            {"error": "This term already exists in the selected scope."},
            status=status.HTTP_409_CONFLICT,
        )

    _invalidate_glossary_cache(tenant_id)
    return Response(serialize_glossary(entry), status=status.HTTP_201_CREATED)


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated, IsAdminUser])
def glossary_detail(request, pk):
    """Read, update or delete one glossary entry in the caller's tenant."""

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    from .models import DomainGlossary

    entry = DomainGlossary.objects.filter(
        pk=pk,
        tenant_id=tenant_id,
    ).first()

    if entry is None:
        return Response(
            {"error": "Glossary entry not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        return Response(serialize_glossary(entry))

    if request.method == "DELETE":
        entry.delete()
        _invalidate_glossary_cache(tenant_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    payload, error = _validate_payload(
        request,
        tenant_id,
        partial=request.method == "PATCH",
    )
    if error:
        return error

    for field, value in payload.items():
        if value is not None:
            setattr(entry, field, value)

    try:
        with transaction.atomic():
            entry.save()
    except IntegrityError:
        return Response(
            {"error": "This term already exists in the selected scope."},
            status=status.HTTP_409_CONFLICT,
        )

    _invalidate_glossary_cache(tenant_id)
    return Response(serialize_glossary(entry))


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsAdminUser])
def glossary_import(request):
    """Bulk upsert glossary rows from a CSV or Excel upload."""

    tenant_id, error = _tenant_id(request)
    if error:
        return error

    upload = request.FILES.get("file")
    if upload is None:
        return Response(
            {"error": "A CSV or Excel file is required in the 'file' field."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        rows, errors = parse_glossary_file(upload.read(), upload.name)
    except GlossaryImportError as exc:
        return Response(
            {"error": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from .models import DomainGlossary

    created = 0
    updated = 0

    for row in rows:
        department_id, dept_error = _resolve_department(
            request,
            tenant_id,
            row["department_ref"],
        )
        if dept_error:
            errors.append({"row": row["row"], "message": dept_error})
            continue

        try:
            with transaction.atomic():
                _, was_created = DomainGlossary.objects.update_or_create(
                    tenant_id=tenant_id,
                    department_id=department_id,
                    term=row["term"],
                    defaults={
                        "synonyms": row["synonyms"],
                        "definition": row["definition"],
                    },
                )
        except IntegrityError:
            errors.append(
                {"row": row["row"], "message": "Duplicate term in file."}
            )
            continue

        if was_created:
            created += 1
        else:
            updated += 1

    if created or updated:
        _invalidate_glossary_cache(tenant_id)

    return Response(
        {
            "created": created,
            "updated": updated,
            "skipped": len(errors),
            "errors": errors,
        },
        status=status.HTTP_200_OK,
    )
