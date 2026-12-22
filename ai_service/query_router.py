"""
Subtask 1 — fast, deterministic Query Router for GraphRAG retrieval.

The router must add microseconds, not seconds, to an answer. Calling the
LLM just to pick a search path would cost more than the search itself and
would introduce another timeout into a pipeline that is already bounded.
Instead this module uses a small, auditable rule set over a normalised
copy of the question.

Three routes are emitted:

``hybrid``
    A factual lookup in one document. Standard vector + keyword search.
``local_graph``
    A question about how entities are connected (who/which/relation/
    multi-hop wording). The answer lives in a 1-2 hop neighbourhood.
``global_graph``
    An analytical question over the whole department (summary, trend,
    average, comparison across documents). The answer lives in community
    summaries.

Global signals win over local ones: "compare the responsibilities of all
managers" is an analytical question even though it mentions a relation.
Unknown or ambiguous questions deliberately fall back to ``hybrid`` — the
cheapest and safest path, which never loses an answer the graph cannot
help with.
"""

from __future__ import annotations

import re

from entity_resolution import normalize_persian


ROUTE_HYBRID = "hybrid"
ROUTE_LOCAL = "local_graph"
ROUTE_GLOBAL = "global_graph"
VALID_ROUTES = (ROUTE_HYBRID, ROUTE_LOCAL, ROUTE_GLOBAL)


# Phrases that only work as whole strings: a bare "who" would fire on
# ordinary chat, and a bare "sum" would fire on "summary" twice.
GLOBAL_PATTERNS = (
    r"\b(summarize|summarise|summary|overview|analysis|analyze|analyse)\b",
    r"\b(trend|statistics|average|across (all|the) (documents|files)|all documents)\b",
    r"\b(how many|compare|comparison|distribution)\s",
    "(خلاصه|به طور کلی|بهطورکلی|تحلیل|روند|میانگین|آمار|توزیع)",
    "(همه اسناد|کلیه اسناد|تمام اسناد|چند سند|در تمامی مدارک)",
    "(به صورت کلی|بطور کلی|به شکل کلی)",
)

LOCAL_PATTERNS = (
    r"\b(relation|relationship|related|connected|link|between)\b",
    r"\b(who|which|whose|responsible|manager|owns|depends on|affects)\b",
    r"\b(how does|why does|what connects)\b",
    "(ارتباط|رابطه|مرتبط|مربوط|همکاری|مسئول|مدیر|متعلق|وابسته|تاثیر|تأثیر)",
    "(چه کسی|کدام|کدامین|چگونه|چرا|از چه کسی|با کدام|بین)",
)

STOPWORDS = {
    "و", "یا", "در", "به", "از", "با", "بر", "برای", "این", "آن", "که",
    "چیست", "چی", "است", "هست", "کدام", "چگونه", "چرا", "چه", "یک", "چند",
    "the", "a", "an", "of", "in", "to", "for", "and", "or", "is", "are",
    "what", "which", "who", "how", "why", "does", "do", "with", "about",
}


def _matches(text: str, patterns) -> list[str]:
    hits = []
    for pattern in patterns:
        if re.search(pattern, text):
            hits.append(pattern)
    return hits


def route_query(query: str) -> dict:
    """Classify one question. Never raises and never calls a model."""

    text = normalize_persian(query or "")

    global_hits = _matches(text, GLOBAL_PATTERNS)
    local_hits = _matches(text, LOCAL_PATTERNS)

    if global_hits:
        route = ROUTE_GLOBAL
        signals = global_hits[:4]
    elif local_hits:
        route = ROUTE_LOCAL
        signals = local_hits[:4]
    else:
        route = ROUTE_HYBRID
        signals = []

    # A bounded, explanatory confidence. It is not a probability: it lets
    # a caller compare routes and makes the decision auditable in the
    # `graph_reasoning` trace returned by the chat API.
    confidence = 0.55 if route == ROUTE_HYBRID else min(0.95, 0.75 + 0.05 * len(signals))

    return {
        "route": route,
        "signals": signals,
        "confidence": round(confidence, 2),
    }


def query_terms(query: str, limit: int = 10) -> list[str]:
    """Tokens used to find query entities in the graph.

    Stopwords are removed because matching "drag-and-drop upload of a new
    document" against every entity whose name contains "and" would pull
    half the graph into a local traversal. Persian ZWNJ and Arabic yeh/kaf
    are normalised first so a query written with a keyboard variant still
    finds the entity stored by extraction.
    """

    text = normalize_persian(query or "")
    tokens = re.findall(r"[\w][\w\-\d]*", text, flags=re.UNICODE)

    terms = []
    for token in tokens:
        token = token.strip("-_")
        if len(token) < 3 or token in STOPWORDS:
            continue
        if token not in terms:
            terms.append(token)

    return terms[: max(1, min(int(limit), 20))]
