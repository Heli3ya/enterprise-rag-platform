from django.urls import path

from .views import (
    DocumentUploadView,
    DocumentStatusView,
    DocumentDeleteView,
    DocumentFileView,
    DocumentPreviewView,
    DocumentVersionView,
    ChunkDetailView,
    community_summary_list,
    community_summary_search,
)

urlpatterns = [
    path("", DocumentUploadView.as_view(), name="document-upload"),
    # Must be registered before the "<int:pk>/" routes so a chunk id
    # is never mistaken for a document id.
    path("chunks/<int:pk>/", ChunkDetailView.as_view(), name="chunk-detail"),
    path(
        "community-summaries/",
        community_summary_list,
        name="community-summary-list",
    ),
    path(
        "community-summaries/search/",
        community_summary_search,
        name="community-summary-search",
    ),
    path(
        "<int:pk>/versions/",
        DocumentVersionView.as_view(),
        name="document-versions",
    ),
    path("<int:pk>/", DocumentStatusView.as_view(), name="document-status"),
    path("<int:pk>/file/", DocumentFileView.as_view(), name="document-file"),
    path(
        "<int:pk>/preview/",
        DocumentPreviewView.as_view(),
        name="document-preview",
    ),
    path("<int:pk>/delete/", DocumentDeleteView.as_view(), name="document-delete"),
]
