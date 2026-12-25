"""FaMTEB-style retrieval benchmark: base embedding vs tenant fine-tuned LoRA.

Computes NDCG@10, MRR and Recall@10 on two evaluation collections:

1. ``famteb_persian_web`` — a deterministic subset of the real Persian MTEB
   retrieval task ``mteb/PersianWebDocumentRetrieval`` (prepared by
   ``benchmarks/prepare_famteb_subset.py`` from the official parquet files).
2. ``customer_multihop`` — the 50 Persian enterprise-policy test documents
   and 34 multi-hop questions with gold ``required_documents`` qrels.

Embeddings are produced in-process by the production serving path
(``adapters.manager.encode``): ``tenant_id=None`` is the untouched base model
and ``tenant_id=<fine_tuned_tenant_id>`` activates the tenant's active LoRA
adapter (verified by the returned ``model_name``).
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np

DEFAULT_BASE_MODEL = "intfloat/multilingual-e5-small"


# --------------------------------------------------------------------------- #
# Pure IR metrics (unit-testable without model loading)
# --------------------------------------------------------------------------- #
def ndcg_at_k(
    qrels: Mapping[str, float], ranked_ids: Sequence[str], k: int = 10
) -> float:
    """Discounted cumulative gain normalized by the ideal ranking."""

    top = list(ranked_ids)[:k]
    gains = [float(qrels.get(doc_id, 0.0)) for doc_id in top]
    dcg = sum(
        gain / math.log2(rank + 2)
        for rank, gain in enumerate(gains)
        if gain > 0
    )
    ideal = sorted((float(v) for v in qrels.values() if v > 0), reverse=True)[:k]
    idcg = sum(
        gain / math.log2(rank + 2) for rank, gain in enumerate(ideal)
    )
    return dcg / idcg if idcg > 0 else 0.0


def mrr(qrels: Mapping[str, float], ranked_ids: Sequence[str]) -> float:
    """Reciprocal rank of the first relevant document."""

    for rank, doc_id in enumerate(ranked_ids, start=1):
        if float(qrels.get(doc_id, 0.0)) > 0:
            return 1.0 / rank
    return 0.0


def recall_at_k(
    qrels: Mapping[str, float], ranked_ids: Sequence[str], k: int = 10
) -> float:
    relevant = {doc_id for doc_id, score in qrels.items() if float(score) > 0}
    if not relevant:
        return 0.0
    retrieved = set(list(ranked_ids)[:k])
    return len(relevant & retrieved) / len(relevant)


def evaluate_ranking(
    qrels_by_query: Mapping[str, Mapping[str, float]],
    ranking_by_query: Mapping[str, Sequence[str]],
    k: int = 10,
) -> dict[str, float]:
    """Mean NDCG@k, MRR and Recall@k over queries that have relevant docs."""

    ndcg_values: list[float] = []
    mrr_values: list[float] = []
    recall_values: list[float] = []
    for qid, qrels in qrels_by_query.items():
        if not any(float(score) > 0 for score in qrels.values()):
            continue
        ranked = ranking_by_query.get(qid, [])
        ndcg_values.append(ndcg_at_k(qrels, ranked, k=k))
        mrr_values.append(mrr(qrels, ranked))
        recall_values.append(recall_at_k(qrels, ranked, k=k))
    if not ndcg_values:
        return {"ndcg_at_10": 0.0, "mrr": 0.0, "recall_at_10": 0.0, "queries": 0}
    return {
        f"ndcg_at_{k}": statistics.fmean(ndcg_values),
        "mrr": statistics.fmean(mrr_values),
        f"recall_at_{k}": statistics.fmean(recall_values),
        "queries": len(ndcg_values),
    }


# --------------------------------------------------------------------------- #
# Dataset loaders
# --------------------------------------------------------------------------- #
def load_famteb_subset(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    qrels_by_query: dict[str, dict[str, float]] = {}
    for row in payload["qrels"]:
        qrels_by_query.setdefault(str(row["query-id"]), {})[
            str(row["corpus-id"])
        ] = float(row["score"])
    return {
        "name": "famteb_persian_web",
        "description": payload.get("dataset", "mteb/PersianWebDocumentRetrieval"),
        "queries": [
            (str(row["_id"]), str(row["text"] or ""))
            for row in payload["queries"]
        ],
        "corpus": [
            (str(row["_id"]), str(row["text"] or ""))
            for row in payload["corpus"]
        ],
        "qrels_by_query": qrels_by_query,
    }


def load_customer_benchmark(
    corpus_dir: Path, questions_path: Path
) -> dict[str, Any]:
    corpus = [
        (path.stem, path.read_text(encoding="utf-8").strip())
        for path in sorted(corpus_dir.glob("*.txt"))
    ]
    known_ids = {doc_id for doc_id, _ in corpus}
    queries: list[tuple[str, str]] = []
    qrels_by_query: dict[str, dict[str, float]] = {}
    for line in questions_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        qid = str(row["id"])
        queries.append((qid, str(row["question"])))
        relevant = {
            str(name).replace(".txt", "")
            for name in row.get("required_documents", [])
        } & known_ids
        qrels_by_query[qid] = {doc_id: 1.0 for doc_id in relevant}
    return {
        "name": "customer_multihop",
        "description": "50 Persian enterprise-policy test documents, 34 multi-hop questions",
        "queries": queries,
        "corpus": corpus,
        "qrels_by_query": qrels_by_query,
    }


# --------------------------------------------------------------------------- #
# Embedding and ranking
# --------------------------------------------------------------------------- #
def _normalize(vectors: np.ndarray) -> np.ndarray:
    matrix = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def encode_both(
    texts: Sequence[str],
    *,
    fine_tuned_tenant_id: int,
    encoder: Callable[..., tuple[Any, str]] | None = None,
    batch_size: int = 32,
) -> dict[str, Any]:
    """Encode texts with the base model and the tenant's fine-tuned adapter."""

    if encoder is None:
        import adapters

        encoder = adapters.manager.encode

    output: dict[str, Any] = {}
    for label, tenant_id in (
        ("base", None),
        ("fine_tuned", fine_tuned_tenant_id),
    ):
        started = time.perf_counter()
        vectors: list[np.ndarray] = []
        model_name = DEFAULT_BASE_MODEL
        for start in range(0, len(texts), batch_size):
            batch = list(texts[start : start + batch_size])
            encoded, name = encoder(
                batch,
                tenant_id=tenant_id,
                show_progress_bar=False,
                convert_to_numpy=True,
            )
            model_name = name
            vectors.append(_normalize(np.asarray(encoded, dtype=np.float32)))
        output[label] = {
            "vectors": np.vstack(vectors) if vectors else np.empty((0, 0)),
            "model_name": model_name,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    return output


def rank_collection(
    collection: dict[str, Any],
    encoded: dict[str, dict[str, Any]],
    *,
    k: int = 10,
) -> dict[str, Any]:
    doc_ids = [doc_id for doc_id, _ in collection["corpus"]]
    query_ids = [qid for qid, _ in collection["queries"]]
    results: dict[str, Any] = {"name": collection["name"]}
    for label, data in encoded.items():
        query_matrix = data["query_vectors"]
        corpus_matrix = data["corpus_vectors"]
        scores = query_matrix @ corpus_matrix.T
        ranking_by_query = {
            qid: [doc_ids[idx] for idx in np.argsort(-scores[row])]
            for row, qid in enumerate(query_ids)
        }
        metrics = evaluate_ranking(
            collection["qrels_by_query"], ranking_by_query, k=k
        )
        # Persist only the top of each ranking: the full 901-document order
        # would add megabytes of audit data without changing the metrics.
        results[label] = {
            "model_name": data["model_name"],
            "metrics": metrics,
            "ranking_by_query": {
                qid: ranking[: max(20, k * 2)]
                for qid, ranking in ranking_by_query.items()
            },
        }
    return results


def run_benchmark(
    collections: Sequence[dict[str, Any]],
    *,
    fine_tuned_tenant_id: int = 1,
    encoder: Callable[..., tuple[Any, str]] | None = None,
    k: int = 10,
) -> dict[str, Any]:
    import main

    if hasattr(main, "models") and hasattr(main.models, "wait_until_ready"):
        main.models.wait_until_ready()

    evaluated: list[dict[str, Any]] = []
    for collection in collections:
        doc_ids, doc_texts = zip(*collection["corpus"]) if collection["corpus"] else ((), ())
        query_ids, query_texts = zip(*collection["queries"]) if collection["queries"] else ((), ())
        encoded_corpus = encode_both(
            doc_texts,
            fine_tuned_tenant_id=fine_tuned_tenant_id,
            encoder=encoder,
        )
        encoded_queries = encode_both(
            query_texts,
            fine_tuned_tenant_id=fine_tuned_tenant_id,
            encoder=encoder,
        )
        combined = {
            label: {
                "model_name": encoded_corpus[label]["model_name"],
                "corpus_vectors": encoded_corpus[label]["vectors"],
                "query_vectors": encoded_queries[label]["vectors"],
                "latency_ms": round(
                    encoded_corpus[label]["latency_ms"]
                    + encoded_queries[label]["latency_ms"],
                    2,
                ),
            }
            for label in ("base", "fine_tuned")
        }
        evaluated.append(rank_collection(collection, combined, k=k))
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fine_tuned_tenant_id": fine_tuned_tenant_id,
        "k": k,
        "collections": evaluated,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# بنچمارک بازیابی FaMTEB: مدل پایه در برابر مدل Fine-tuned",
        "",
        f"- تاریخ اجرا: `{report['generated_at']}`",
        f"- tenant مدل Fine-tuned: `{report['fine_tuned_tenant_id']}`",
        "- معیارها: `NDCG@10`، `MRR` و `Recall@10` ( FaMTEB / MTEB retrieval )",
        "",
        "## نتایج عددی",
        "",
        "| مجموعه دادگان | مدل | NDCG@10 | MRR | Recall@10 | تعداد پرسش |",
        "|---|---|---|---|---|---|",
    ]
    for item in report["collections"]:
        for label, title in (("base", "پایه"), ("fine_tuned", "Fine-tuned")):
            data = item[label]
            m = data["metrics"]
            lines.append(
                f"| `{item['name']}` | {title} (`{data['model_name']}`) | "
                f"{m['ndcg_at_10']:.4f} | {m['mrr']:.4f} | "
                f"{m['recall_at_10']:.4f} | {m['queries']} |"
            )
        base = item["base"]["metrics"]
        tuned = item["fine_tuned"]["metrics"]
        lines.append(
            f"| **اختلاف (`{item['name']}`)** | Fine-tuned − Base | "
            f"{tuned['ndcg_at_10'] - base['ndcg_at_10']:+.4f} | "
            f"{tuned['mrr'] - base['mrr']:+.4f} | "
            f"{tuned['recall_at_10'] - base['recall_at_10']:+.4f} | — |"
        )
    lines.extend(
        [
            "",
            "## یادداشت روش‌شناسی",
            "",
            "- مجموعه `famteb_persian_web` زیرمجموعه قطعی (seed=42) از "
            "`mteb/PersianWebDocumentRetrieval` است: ۶۰ پرسش با qrels مثبت، "
            "۹۰۱ سند فهرست و qrels محدود به همان مجموعه (برای اجرای CPU-only).",
            "- مجموعه `customer_multihop` شامل ۵۰ سند سیاست سازمانی فارسی و ۳۴ "
            "پرسش چندمرحله‌ای با qrels طلایی `required_documents` است.",
            "- مدل پایه در پلتفرم `intfloat/multilingual-e5-small` است؛ "
            "اگر در محیط دیگری Hakim/BGE-m3 پیکربندی شود، همان مسیر "
            "`adapters.manager.encode` بدون تغییر کد استفاده می‌شود.",
            "- بردارها L2 نرمال شده و شباهت کسینوسی محاسبه شده است.",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--famteb-subset",
        type=Path,
        default=Path("benchmarks/data/famteb/subset.json"),
    )
    parser.add_argument(
        "--corpus-dir",
        type=Path,
        default=Path("benchmarks/multihop/corpus"),
    )
    parser.add_argument(
        "--questions",
        type=Path,
        default=Path("benchmarks/multihop/questions.jsonl"),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("benchmarks/results"),
    )
    parser.add_argument("--fine-tuned-tenant-id", type=int, default=1)
    parser.add_argument("--k", type=int, default=10)
    args = parser.parse_args()

    collections = [
        load_famteb_subset(args.famteb_subset),
        load_customer_benchmark(args.corpus_dir, args.questions),
    ]
    report = run_benchmark(
        collections,
        fine_tuned_tenant_id=args.fine_tuned_tenant_id,
        k=args.k,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "famteb_retrieval_benchmark.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (args.output_dir / "famteb_retrieval_benchmark.md").write_text(
        render_markdown(report), encoding="utf-8"
    )
    print(render_markdown(report))


if __name__ == "__main__":
    main()
