from django.db import models
from django.conf import settings
from pgvector.django import VectorField, HnswIndex
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector
from departments.models import Department


def tenant_document_upload_to(instance, filename):
    """
    Store each document inside its tenant-specific directory.
    """

    if instance.tenant_id is None:
        raise ValueError(
            "Cannot store a document without an assigned tenant."
        )

    # Keep only the filename, not any user-supplied directory path.
    safe_filename = filename.replace("\\", "/").rsplit("/", 1)[-1]

    if not safe_filename:
        raise ValueError("Invalid document filename.")

    return (
        f"documents/tenant_{instance.tenant_id}/"
        f"{safe_filename}"
    )


class Document(models.Model):
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="documents",
    )

    STATUS_CHOICES = (
        ("Pending", "Pending"),
        ("Processing", "Processing"),
        ("Indexed", "Indexed"),
        ("Failed", "Failed"),
        # A version that a newer upload has replaced. Its text stays in
        # the database so old citations still resolve, but its vectors
        # are dropped: the search engine must never cite a superseded
        # procedure as if it were current.
        ("Archived", "Archived"),
    )

    title = models.CharField(max_length=255)
    file_size = models.PositiveBigIntegerField(default=0)
    file_path = models.FileField(
        upload_to=tenant_document_upload_to
    )
    # Wide enough for the full OOXML MIME types. A `.docx` is
    # `application/vnd.openxmlformats-officedocument.wordprocessingml.document`
    # — 71 characters — so the old 20 silently depended on libmagic
    # answering `application/octet-stream`, and the first `.xlsx` upload
    # failed at the database with "value too long".
    file_type = models.CharField(max_length=100)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="Pending",
    )

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
    )

    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
    )

    is_public = models.BooleanField(default=False)

    # True for documents the platform writes itself (today: the
    # department onboarding guide). They are chunked and searchable like
    # any other document, but they are not user content: the dashboard
    # keeps showing "no documents yet" until a real file is uploaded, and
    # the analytics totals ignore them.
    is_system = models.BooleanField(default=False)

    # Version chain. A document uploaded for the first time is v1 with
    # no parent; a replacement points at the version it replaces and
    # carries that version's number plus one. The link is to the
    # *previous* version, not to the root, so the chain records the
    # order in which the document changed.
    version = models.PositiveIntegerField(default=1)

    parent_document = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="next_versions",
    )

    # When a newer version retired this row. `status` answers "is it
    # searchable?", this answers "since when?" — the question an audit
    # asks and the status field cannot.
    archived_at = models.DateTimeField(null=True, blank=True)

    # When the cleanup worker removed this version's searchable
    # footprint: chunks tombstoned, vectors deleted. NULL means "not
    # purged yet". It doubles as the worker's idempotency marker, so a
    # retried task can tell "already done" from "nothing to do".
    purged_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # Two concurrent uploads both computing "v2" for the same
            # parent would fork the chain. The lock in the view makes
            # that rare; this makes it impossible.
            models.UniqueConstraint(
                fields=["parent_document", "version"],
                name="unique_document_version_per_parent",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1),
                name="document_version_at_least_one",
            ),
        ]
        indexes = [
            # The document list filters by tenant and hides archived
            # rows on every page load.
            models.Index(
                fields=["tenant", "status"],
                name="document_tenant_status_idx",
            ),
        ]

    def __str__(self):
        if self.version and self.version > 1:
            return f"{self.title} (v{self.version})"

        return self.title

    @property
    def is_archived(self):
        return self.status == "Archived"


class DocumentChunk(models.Model):
    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="chunks",
    )

    content = models.TextField()
    chunk_index = models.PositiveIntegerField()

    # A superseded version keeps its text so citations issued against
    # it still resolve, but its chunks are tombstoned so no retrieval
    # path can return them. Deleting the row instead would blank the
    # sources of answers that were already delivered to a user.
    is_active = models.BooleanField(default=True)

    purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["chunk_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "chunk_index"],
                name="unique_document_chunk_index",
            )
        ]
        indexes = [
            GinIndex(
                SearchVector("content", config="simple"),
                name="documentchunk_content_fts_idx",
            ),
            # Partial: every retrieval query asks for the live chunks of
            # a document, and tombstoned rows are never read. Keeping
            # them out of the index keeps it small as revisions pile up.
            models.Index(
                fields=["document"],
                name="documentchunk_active_idx",
                condition=models.Q(is_active=True),
            ),
        ]

    def __str__(self):
        return f"{self.document.title} - Chunk {self.chunk_index}"


class Embedding(models.Model):
    chunk = models.ForeignKey(
        DocumentChunk,
        on_delete=models.CASCADE,
        related_name="embeddings",
    )

    embedding_vector = VectorField(dimensions=384)
    model_name = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One vector per chunk per model version. Re-indexing writes a
            # new model_name beside the active one, and re-running the same
            # job must update instead of duplicating.
            models.UniqueConstraint(
                fields=["chunk", "model_name"],
                name="unique_chunk_embedding_model",
            ),
        ]
        indexes = [
            models.Index(
                fields=["model_name"],
                name="embedding_model_name_idx",
            ),
            HnswIndex(
                name="embedding_vector_hnsw_idx",
                fields=["embedding_vector"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            )
        ]

    def __str__(self):
        return f"{self.chunk} - {self.model_name}"


class TenantEmbeddingModel(models.Model):
    """One versioned LoRA adapter trained on a tenant's own data.

    The base embedding model stays shared and immutable. Each row points
    at the versioned adapter files in object storage and at the matching
    vectors in `Embedding` (whose `model_name` equals `name`). Exactly one
    row per tenant can be active; switching is a single transaction after
    the background re-index has completed.
    """

    STATUS_PENDING = "pending"
    STATUS_TRAINING = "training"
    STATUS_READY = "ready"
    STATUS_REINDEXING = "reindexing"
    STATUS_ACTIVE = "active"
    STATUS_FAILED = "failed"
    STATUS_ARCHIVED = "archived"

    STATUS_CHOICES = (
        (STATUS_PENDING, "Pending"),
        (STATUS_TRAINING, "Training"),
        (STATUS_READY, "Ready"),
        (STATUS_REINDEXING, "Re-indexing"),
        (STATUS_ACTIVE, "Active"),
        (STATUS_FAILED, "Failed"),
        (STATUS_ARCHIVED, "Archived"),
    )

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="embedding_models",
    )
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=100)
    base_model_name = models.CharField(max_length=200)
    adapter_key = models.CharField(max_length=500, blank=True, default="")
    adapter_sha256 = models.CharField(max_length=64, blank=True, default="")
    dataset_key = models.CharField(max_length=500, blank=True, default="")
    dataset_size = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )
    is_active = models.BooleanField(default=False)
    progress_total = models.PositiveIntegerField(default=0)
    progress_processed = models.PositiveIntegerField(default=0)
    metrics = models.JSONField(default=dict, blank=True)
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    trained_at = models.DateTimeField(null=True, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "version"],
                name="unique_tenant_embedding_model_version",
            ),
            models.UniqueConstraint(
                fields=["tenant"],
                condition=models.Q(is_active=True),
                name="one_active_embedding_model_per_tenant",
            ),
        ]
        indexes = [
            models.Index(
                fields=["tenant", "is_active"],
                name="tenant_embedding_active_idx",
            ),
            models.Index(
                fields=["tenant", "status"],
                name="tenant_embedding_status_idx",
            ),
        ]

    def __str__(self):
        state = "active" if self.is_active else self.status
        return f"tenant {self.tenant_id} - v{self.version} ({state})"


class SearchQuery(models.Model):
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="search_queries",
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="search_queries",
    )

    query_text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["-created_at"],
                name="searchquery_created_idx",
            ),
        ]

    def __str__(self):
        return self.query_text


class QueryResult(models.Model):
    query = models.ForeignKey(
        SearchQuery,
        on_delete=models.CASCADE,
        related_name="results",
    )

    chunk = models.ForeignKey(
        DocumentChunk,
        on_delete=models.CASCADE,
        related_name="query_results",
    )

    relevance_score = models.FloatField()

    def __str__(self):
        return f"{self.query.query_text} - Chunk {self.chunk_id}"



class GraphCommunitySummary(models.Model):
    """A persisted, searchable summary of one detected graph community.

    Rows are keyed by (tenant, department, community_id): the community id
    already encodes the hierarchy level, and the scope pair is part of the
    graph's uniqueness rule. No query may read across either boundary.
    """

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="graph_community_summaries",
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
        related_name="graph_community_summaries",
    )
    community_id = models.CharField(max_length=120)
    level = models.PositiveIntegerField(default=0)
    parent_community_id = models.CharField(
        max_length=120, blank=True, default=""
    )
    title = models.CharField(max_length=255, blank=True, default="")
    summary_fa = models.TextField(blank=True, default="")
    summary_en = models.TextField(blank=True, default="")
    key_points = models.JSONField(default=list, blank=True)
    source_documents = models.JSONField(default=list, blank=True)
    entity_count = models.PositiveIntegerField(default=0)
    score = models.FloatField(default=0.0)
    summary_vector = VectorField(dimensions=384)
    model_name = models.CharField(
        max_length=100, default="intfloat/multilingual-e5-small"
    )
    source_signature = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "department", "community_id"],
                name="unique_graph_community_scope",
            ),
        ]
        indexes = [
            HnswIndex(
                name="graph_community_vector_hnsw_idx",
                fields=["summary_vector"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            ),
            models.Index(
                fields=["tenant", "department", "level"],
                name="graph_community_level_idx",
            ),
            models.Index(
                fields=["tenant", "department", "-updated_at"],
                name="graph_community_updated_idx",
            ),
        ]

    def __str__(self):
        return f"{self.community_id} (L{self.level})"


class GraphCommunityRebuildState(models.Model):
    """Incremental-rebuild cursor: one row per tenant/department pair."""

    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="graph_community_rebuild_states",
    )
    department = models.ForeignKey(
        Department,
        on_delete=models.CASCADE,
        related_name="graph_community_rebuild_states",
    )
    source_signature = models.CharField(max_length=64, blank=True, default="")
    pending_signature = models.CharField(max_length=64, blank=True, default="")
    last_rebuilt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "department"],
                name="unique_graph_community_rebuild_scope",
            ),
        ]

    def __str__(self):
        return f"community rebuild {self.tenant_id}:{self.department_id}"
