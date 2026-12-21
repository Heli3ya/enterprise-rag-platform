
import logging
import mimetypes
from urllib.parse import quote

from django.db import IntegrityError, connection, transaction
from django.http import FileResponse, Http404
from django.utils.decorators import method_decorator
from django_ratelimit.decorators import ratelimit

from rest_framework import generics, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, Throttled
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from drf_spectacular.utils import OpenApiParameter, extend_schema

from api.audit import create_audit_log
from api.permissions import IsDepartmentMember
from api.services import generate_query_embedding

from .highlighting import find_highlights
from .links import document_file_url
from .models import Document, DocumentChunk, GraphCommunitySummary
from .preview import (
    PreviewFileMissing,
    PreviewUnavailable,
    extract_document_text,
)
from .serializers import (
    DocumentSerializer,
    DocumentStatusSerializer,
    DocumentListSerializer,
    DocumentVersionSerializer,
    ChunkDetailSerializer,
)
from .filetypes import effective_file_type
from .tasks import cleanup_document_graph_task, process_document
from .versioning import (
    ARCHIVED_STATUS,
    VersionConflict,
    archive_document,
    delete_chain,
    latest_version,
    next_version_number,
    version_chain,
)


logger = logging.getLogger(__name__)


@extend_schema(
    request=DocumentSerializer,
    responses=DocumentSerializer,
)
class DocumentUploadView(generics.ListCreateAPIView):
    permission_classes = [IsDepartmentMember]
    parser_classes = [MultiPartParser, FormParser]

    def get_queryset(self):
        user = self.request.user

        if user.tenant_id is None:
            return Document.objects.none()

        queryset = (
            Document.objects
            .filter(tenant_id=user.tenant_id)
            .select_related("department")
            .order_by("-created_at")
        )

        # The list is "what can I work with", not "what has ever
        # existed": superseded versions would double every row after a
        # few edits. History stays reachable through `include_archived`
        # and through the versions endpoint.
        include_archived = self.request.query_params.get(
            "include_archived",
            "",
        ).lower() in {"1", "true", "yes"}

        if not include_archived:
            queryset = queryset.exclude(status=ARCHIVED_STATUS)

        return queryset

    def get_serializer_class(self):
        if self.request.method == "GET":
            return DocumentListSerializer
        return DocumentSerializer

    def perform_create(self, serializer):
        user = self.request.user
        department = serializer.validated_data["department"]
        file = self.request.FILES.get("file_path")

        if user.tenant_id is None:
            raise PermissionDenied(
                "Your account is not assigned to an organization."
            )

        if department.tenant_id != user.tenant_id:
            raise PermissionDenied(
                "You cannot upload documents to another organization."
            )

        if user.department_id != department.id and user.role != "Admin":
            raise PermissionDenied(
                "You cannot upload documents to this department."
            )

        # The stored type drives both the extractor and what the UI
        # shows, so it has to be the resolved one: a spreadsheet would
        # otherwise be recorded as `application/zip`.
        file_type = effective_file_type(file)
        file.seek(0)

        document = serializer.save(
            tenant_id=user.tenant_id,
            uploaded_by=user,
            status="Pending",
            file_type=file_type,
            file_size=file.size,
        )

        create_audit_log(user, "UPLOAD")

        def enqueue_processing():
            try:
                process_document.delay(document.id)
            except Exception:
                # A broker outage must not turn a successful upload into
                # a 500 response, and the document must not stay
                # "Pending" forever.
                logger.exception(
                    "Failed to enqueue processing for document %s",
                    document.id,
                )
                Document.objects.filter(id=document.id).update(
                    status="Failed",
                )

        transaction.on_commit(enqueue_processing)

    @method_decorator(
        ratelimit(
            key="user",
            rate="10/h",
            method="POST",
            block=False,
        )
    )
    def create(self, request, *args, **kwargs):
        if getattr(request, "limited", False):
            raise Throttled(
                detail="Upload rate limit exceeded. Try again later."
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)

        return Response(
            {
                "document_id": serializer.instance.id,
                "status": serializer.instance.status,
            },
            status=status.HTTP_201_CREATED,
        )


class DocumentStatusView(generics.RetrieveAPIView):
    serializer_class = DocumentStatusSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user

        if user.tenant_id is None:
            return Document.objects.none()

        return Document.objects.filter(
            tenant_id=user.tenant_id
        ).select_related("department")

    def get_object(self):
        document = super().get_object()
        user = self.request.user

        if (
            user.role != "Admin"
            and document.department_id != user.department_id
        ):
            raise PermissionDenied(
                "You do not have permission to access this document."
            )

        return document


class DocumentDeleteView(generics.DestroyAPIView):
    serializer_class = DocumentSerializer
    permission_classes = [IsDepartmentMember]

    def get_queryset(self):
        user = self.request.user

        if user.tenant_id is None:
            return Document.objects.none()

        return Document.objects.filter(
            tenant_id=user.tenant_id
        )

    def get_object(self):
        document = super().get_object()
        user = self.request.user

        if (
            document.uploaded_by_id != user.id
            and user.role != "Admin"
        ):
            raise PermissionDenied(
                "You do not have permission to delete this document."
            )

        return document

    def perform_destroy(self, instance):
        # Capture the graph scope before the rows disappear. The graph
        # cleanup is queued after commit so the request never waits for
        # the AI service, and so a rolled-back delete leaves the graph
        # untouched.
        tenant_id = instance.tenant_id
        department_id = instance.department_id
        document_id = instance.id
        chunk_ids = list(
            DocumentChunk.objects
            .filter(document_id=instance.id)
            .values_list("id", flat=True)
        )

        # The whole chain, not just the row that was clicked: the
        # archived versions are hidden from the list, so leaving them
        # behind would leave files nobody can ever delete.
        delete_chain(instance)

        transaction.on_commit(
            lambda: cleanup_document_graph_task.delay(
                tenant_id,
                department_id,
                document_id,
                chunk_ids,
            )
        )
        create_audit_log(self.request.user, "DELETE")


@extend_schema(
    request=DocumentVersionSerializer,
    responses=DocumentVersionSerializer,
)
class DocumentVersionView(generics.GenericAPIView):
    """
    Upload a replacement for an existing document, and list its chain.

    `POST` creates a new `Document` row rather than overwriting the old
    one: the previous text must stay readable, because citations that
    were issued against it are still in people's chat history. The new
    row carries `version = parent.version + 1`, points at its parent,
    and the parent is retired to `Archived` in the same transaction.

    `GET` returns the whole chain, oldest first, so the UI can show
    "v3 of 5" without walking links itself.
    """

    permission_classes = [IsDepartmentMember]
    parser_classes = [MultiPartParser, FormParser]
    serializer_class = DocumentVersionSerializer

    def get_queryset(self):
        user = self.request.user

        if user.tenant_id is None:
            return Document.objects.none()

        return (
            Document.objects
            .filter(
                tenant_id=user.tenant_id,
                department__tenant_id=user.tenant_id,
            )
            .select_related("department", "parent_document", "uploaded_by")
        )

    def get_object(self):
        document = super().get_object()
        user = self.request.user

        # Same rule as uploading: your own department, or any
        # department if you are an Admin of the tenant.
        if (
            user.role != "Admin"
            and document.department_id != user.department_id
        ):
            raise PermissionDenied(
                "You do not have permission to version this document."
            )

        return document

    def get(self, request, pk):
        document = self.get_object()
        chain = version_chain(document)
        newest = chain[-1]

        return Response(
            {
                "document_id": document.id,
                "version": document.version,
                "latest_document_id": newest.id,
                "versions": [
                    {
                        "id": item.id,
                        "version": item.version,
                        "title": item.title,
                        "status": item.status,
                        "file_size": item.file_size,
                        "created_at": item.created_at,
                        "archived_at": item.archived_at,
                        # When the cleanup worker took this version out
                        # of the index. NULL on an archived row means
                        # the purge is still queued.
                        "purged_at": item.purged_at,
                        "is_current": (
                            item.id == newest.id
                            and item.status != ARCHIVED_STATUS
                        ),
                    }
                    for item in chain
                ],
            }
        )

    @method_decorator(
        ratelimit(
            key="user",
            rate="10/h",
            method="POST",
            block=False,
        )
    )
    def post(self, request, pk):
        if getattr(request, "limited", False):
            raise Throttled(
                detail="Upload rate limit exceeded. Try again later."
            )

        document = self.get_object()
        user = request.user

        if document.is_system:
            return Response(
                {
                    "error": (
                        "Platform-generated documents cannot be versioned."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        file = serializer.validated_data["file_path"]
        requested_title = (
            serializer.validated_data.get("title") or ""
        ).strip()

        try:
            new_document = self._create_version(
                document=document,
                user=user,
                file=file,
                title=requested_title or document.title,
            )
        except VersionConflict as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_409_CONFLICT,
            )
        except IntegrityError:
            # Two uploads computed the same version number. The unique
            # constraint rejected the loser; telling it to reload is
            # better than silently creating a fork.
            return Response(
                {
                    "error": (
                        "A new version was created at the same time. "
                        "Reload the document and try again."
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )

        create_audit_log(user, "VERSION")

        def enqueue_processing():
            try:
                process_document.delay(new_document.id)
            except Exception:
                logger.exception(
                    "Failed to enqueue processing for document %s",
                    new_document.id,
                )
                Document.objects.filter(id=new_document.id).update(
                    status="Failed",
                )

        transaction.on_commit(enqueue_processing)

        return Response(
            {
                "document_id": new_document.id,
                "version": new_document.version,
                "parent_document_id": document.id,
                "archived_document_id": document.id,
                "status": new_document.status,
            },
            status=status.HTTP_201_CREATED,
        )

    def _create_version(self, document, user, file, title):
        """
        Create the replacement and retire its parent, atomically.

        The row lock is what makes "version = parent.version + 1" safe:
        without it two uploads read v1, both compute v2, and the unique
        constraint turns one of them into a confusing 500 instead of a
        clean conflict. The constraint stays as the backstop.
        """

        with transaction.atomic():
            locked = (
                Document.objects
                .select_for_update()
                .get(pk=document.pk)
            )

            if locked.status == ARCHIVED_STATUS:
                newest = latest_version(locked)

                raise VersionConflict(
                    "This version has already been superseded. "
                    f"Upload the new version of document {newest.id} "
                    f"(v{newest.version}) instead."
                )

            new_document = Document.objects.create(
                tenant_id=locked.tenant_id,
                title=title,
                file_path=file,
                file_type=effective_file_type(file),
                file_size=file.size,
                status="Pending",
                uploaded_by=user,
                department_id=locked.department_id,
                is_public=locked.is_public,
                version=next_version_number(locked),
                parent_document=locked,
            )

            archive_document(locked)

            return new_document


def can_access_document(user, document):
    """
    Single source of truth for "may this user read this document?".

    Mirrors the rules already enforced by search and citations:
    same tenant, and same department unless the user is an Admin.
    """

    if not user or not user.is_authenticated:
        return False

    if user.tenant_id is None or document.tenant_id != user.tenant_id:
        return False

    if document.department.tenant_id != user.tenant_id:
        return False

    if user.role == "Admin":
        return True

    return document.department_id == user.department_id


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="q",
            type=str,
            location=OpenApiParameter.QUERY,
            description=(
                "The question that produced this citation. When provided, "
                "`highlights` marks the matching ranges inside `content`."
            ),
        ),
    ],
)
class ChunkDetailView(generics.RetrieveAPIView):
    """
    Resolve a citation marker (`[93]`) into the passage that was
    actually retrieved, plus the document it came from.
    """

    serializer_class = ChunkDetailSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user

        if user.tenant_id is None:
            return DocumentChunk.objects.none()

        return (
            DocumentChunk.objects
            .select_related(
                "document",
                "document__department",
                "document__uploaded_by",
            )
            .filter(
                document__tenant_id=user.tenant_id,
                document__department__tenant_id=user.tenant_id,
            )
        )

    def get_object(self):
        chunk = super().get_object()

        if not can_access_document(self.request.user, chunk.document):
            raise PermissionDenied(
                "You do not have permission to access this citation."
            )

        return chunk


class DocumentFileView(generics.GenericAPIView):
    """
    Serve the original uploaded file behind authentication.

    The `/media/` URL is intentionally not used here: it is public
    and would let anyone who guesses a path read tenant documents.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = DocumentStatusSerializer

    def get(self, request, pk):
        document = (
            Document.objects
            .select_related("department")
            .filter(pk=pk)
            .first()
        )

        if document is None:
            raise Http404("Document not found.")

        if not can_access_document(request.user, document):
            raise PermissionDenied(
                "You do not have permission to access this file."
            )

        try:
            file_handle = document.file_path.open("rb")
        except (FileNotFoundError, ValueError):
            raise Http404("The stored file is no longer available.")

        filename = document.file_path.name.rsplit("/", 1)[-1] or "document"

        content_type = (
            document.file_type
            or mimetypes.guess_type(filename)[0]
            or "application/octet-stream"
        )

        response = FileResponse(
            file_handle,
            content_type=content_type,
            as_attachment=False,
        )

        # Browsers must not re-interpret the bytes as HTML/JS even if
        # a file was uploaded with a misleading name.
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Security-Policy"] = "sandbox"

        # RFC 5987 encoding keeps non-ASCII filenames intact.
        response["Content-Disposition"] = (
            f"inline; filename*=UTF-8''{quote(filename)}"
        )

        return response


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="q",
            type=str,
            location=OpenApiParameter.QUERY,
            description=(
                "The question behind the citation. When provided, "
                "`highlights` marks every matching range in `content`."
            ),
        ),
    ],
)
class DocumentPreviewView(generics.GenericAPIView):
    """
    Extracted text of a whole document, with the cited query highlighted.

    This is what makes "open the source" useful for formats the browser
    cannot render on its own (PDF, DOCX): the drawer shows the real
    document text and scrolls to the matched lines.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = DocumentStatusSerializer

    def get(self, request, pk):
        document = (
            Document.objects
            .select_related("department")
            .filter(pk=pk)
            .first()
        )

        if document is None:
            raise Http404("Document not found.")

        if not can_access_document(request.user, document):
            raise PermissionDenied(
                "You do not have permission to access this document."
            )

        try:
            content, truncated = extract_document_text(document)
        except PreviewFileMissing as exc:
            raise Http404(str(exc))
        except PreviewUnavailable as exc:
            return Response(
                {"error": str(exc)},
                status=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            )

        highlights, matched_terms = find_highlights(
            content,
            request.query_params.get("q", ""),
        )

        return Response(
            {
                "document_id": document.id,
                "title": document.title,
                "filename": document.file_path.name.rsplit("/", 1)[-1],
                "file_type": document.file_type,
                "file_url": document_file_url(document.id),
                "department": document.department.name,
                "content": content,
                "highlights": highlights,
                "matched_terms": matched_terms,
                "truncated": truncated,
            },
            status=status.HTTP_200_OK,
        )



@api_view(["GET"])
@permission_classes([IsDepartmentMember])
def community_summary_list(request):
    """List the persisted community summaries of the caller's department."""

    if request.user.tenant_id is None:
        return Response(
            {"error": "Tenant membership is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    rows = list(
        GraphCommunitySummary.objects
        .filter(
            tenant_id=request.user.tenant_id,
            department_id=request.user.department_id,
        )
        .order_by("level", "community_id")
        .values(
            "community_id", "level", "parent_community_id", "title",
            "summary_fa", "summary_en", "key_points", "source_documents",
            "entity_count", "score", "updated_at",
        )
    )
    return Response({"count": len(rows), "results": rows})


@api_view(["POST"])
@permission_classes([IsDepartmentMember])
def community_summary_search(request):
    """Cosine-search the caller's community summaries in pgvector."""

    if request.user.tenant_id is None:
        return Response(
            {"error": "Tenant membership is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    query = request.data.get("query", "")
    if not isinstance(query, str) or not query.strip():
        return Response(
            {"error": "query is required."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        top_k = min(20, max(1, int(request.data.get("top_k", 5))))
    except (TypeError, ValueError):
        return Response(
            {"error": "top_k must be an integer."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    vector = generate_query_embedding(query.strip())
    literal = "[" + ",".join(str(float(value)) for value in vector) + "]"
    table = GraphCommunitySummary._meta.db_table

    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT community_id, level, title, summary_fa, summary_en, "
            f"1 - (summary_vector <=> %s::vector) AS similarity "
            f"FROM {table} "
            f"WHERE tenant_id = %s AND department_id = %s "
            f"ORDER BY summary_vector <=> %s::vector LIMIT %s",
            [literal, request.user.tenant_id, request.user.department_id, literal, top_k],
        )
        columns = [column[0] for column in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]

    return Response({"query": query.strip(), "results": rows})
