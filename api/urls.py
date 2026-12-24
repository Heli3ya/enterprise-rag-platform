from django.urls import path
from rest_framework_simplejwt.views import (
    TokenRefreshView,
)

from accounts.views import LoginView

from .embedding_views import (
    embedding_model_activate,
    embedding_model_detail,
    embedding_model_list,
    embedding_model_reindex,
    embedding_model_rollback,
    embedding_model_train,
)
from .glossary_views import (
    glossary_detail,
    glossary_import,
    glossary_list_create,
)
from .views import (
    create_embeddings,
    semantic_search_view,
    search_query_view,
    rag_query_view,
    chat_ask_view,
    chat_feedback_view,
    audit_logs_view,
    admin_analytics_view,
    quality_metrics_view,
    quality_feedback_view,
    current_user_view,
    health_view,
)

urlpatterns = [
    path("health/", health_view, name="health"),
    path("auth/login/", LoginView.as_view(), name="token_obtain_pair"),
    path("auth/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("auth/me/", current_user_view, name="current_user"),
    path("embeddings/create/", create_embeddings, name="create_embeddings"),
    path("search/", semantic_search_view, name="semantic_search"),
    path("query/search/", search_query_view, name="search_query"),
    path("query/ask/", rag_query_view, name="rag_query"),
    path("chat/ask/", chat_ask_view, name="chat_ask"),
    path("chat/feedback/", chat_feedback_view, name="chat_feedback"),
    path("audit-logs/", audit_logs_view, name="audit_logs"),
    path("admin/analytics/", admin_analytics_view, name="admin_analytics"),
    path(
        "admin/quality-metrics/",
        quality_metrics_view,
        name="quality_metrics",
    ),
    path(
        "admin/quality-feedback/",
        quality_feedback_view,
        name="quality_feedback",
    ),
    path("glossary/", glossary_list_create, name="glossary_list_create"),
    path(
        "glossary/import/",
        glossary_import,
        name="glossary_import",
    ),
    path(
        "glossary/<int:pk>/",
        glossary_detail,
        name="glossary_detail",
    ),
    path(
        "admin/embedding-models/",
        embedding_model_list,
        name="embedding_model_list",
    ),
    path(
        "admin/embedding-models/train/",
        embedding_model_train,
        name="embedding_model_train",
    ),
    path(
        "admin/embedding-models/<int:pk>/",
        embedding_model_detail,
        name="embedding_model_detail",
    ),
    path(
        "admin/embedding-models/<int:pk>/activate/",
        embedding_model_activate,
        name="embedding_model_activate",
    ),
    path(
        "admin/embedding-models/<int:pk>/rollback/",
        embedding_model_rollback,
        name="embedding_model_rollback",
    ),
    path(
        "admin/embedding-models/<int:pk>/reindex/",
        embedding_model_reindex,
        name="embedding_model_reindex",
    ),
]