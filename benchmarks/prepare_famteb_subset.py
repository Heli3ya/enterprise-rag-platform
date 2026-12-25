"""Prepare a reproducible FaMTEB (mteb/PersianWebDocumentRetrieval) subset.

The full corpus has 166,819 Persian web documents and 18,308 qrel rows.
Embedding the entire corpus on a CPU-only host is infeasible for a sprint
benchmark, so this script builds a deterministic, documented subset:

* up to ``--queries`` queries with at least one positive (score=1) qrel,
* all positive documents for those queries,
* ``--negatives`` additional documents sampled from the qrel negatives
  (plus random corpus fillers when needed) as distractors,
* qrels restricted to the selected (query, corpus) pairs.

Output: JSON file consumable by ``ai_service/evaluation/famteb_benchmark.py``
without requiring pyarrow inside the AI service container.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path

import pyarrow.parquet as pq


def build_subset(
    data_dir: Path,
    output: Path,
    *,
    num_queries: int = 60,
    negatives: int = 340,
    seed: int = 42,
) -> dict:
    rng = random.Random(seed)

    queries_table = pq.read_table(data_dir / "queries.parquet")
    qrels_table = pq.read_table(data_dir / "qrels.parquet")
    corpus_table = pq.read_table(data_dir / "corpus.parquet")

    query_texts = {
        str(row["_id"]): str(row["text"] or "")
        for row in queries_table.to_pylist()
    }
    corpus_texts = {
        str(row["_id"]): str(row["title"] or "") + " " + str(row["text"] or "")
        for row in corpus_table.to_pylist()
    }

    positives_by_query: dict[str, list[str]] = defaultdict(list)
    all_negatives: list[str] = []
    for row in qrels_table.to_pylist():
        qid = str(row["query-id"])
        cid = str(row["corpus-id"])
        if cid not in corpus_texts or qid not in query_texts:
            continue
        if float(row["score"] or 0) > 0:
            positives_by_query[qid].append(cid)
        else:
            all_negatives.append(cid)

    eligible = sorted(
        qid for qid, docs in positives_by_query.items() if docs
    )
    rng.shuffle(eligible)
    selected_queries = eligible[:num_queries]

    selected_docs: set[str] = set()
    qrels: list[dict] = []
    for qid in selected_queries:
        for cid in positives_by_query[qid]:
            selected_docs.add(cid)
            qrels.append({"query-id": qid, "corpus-id": cid, "score": 1})

    unique_negatives = sorted(set(all_negatives) - selected_docs)
    rng.shuffle(unique_negatives)
    for cid in unique_negatives[:negatives]:
        selected_docs.add(cid)

    if len(selected_docs) < negatives + len(selected_queries):
        fillers = [cid for cid in corpus_texts if cid not in selected_docs]
        rng.shuffle(fillers)
        for cid in fillers[: max(0, negatives - len(selected_docs))]:
            selected_docs.add(cid)

    # Include explicit score=0 qrels for the sampled negatives so NDCG/MRR
    # use the same judged pool as FaMTEB rather than assuming unjudged=0 only.
    selected_doc_set = selected_docs
    for row in qrels_table.to_pylist():
        qid = str(row["query-id"])
        cid = str(row["corpus-id"])
        if (
            qid in selected_queries
            and cid in selected_doc_set
            and float(row["score"] or 0) == 0
        ):
            qrels.append({"query-id": qid, "corpus-id": cid, "score": 0})

    payload = {
        "dataset": "mteb/PersianWebDocumentRetrieval (FaMTEB-style Persian retrieval)",
        "seed": seed,
        "queries": [
            {"_id": qid, "text": query_texts[qid]} for qid in selected_queries
        ],
        "corpus": [
            {"_id": cid, "text": corpus_texts[cid]}
            for cid in sorted(selected_docs)
        ],
        "qrels": qrels,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return {
        "queries": len(payload["queries"]),
        "corpus": len(payload["corpus"]),
        "qrels": len(qrels),
        "positive_qrels": sum(1 for row in qrels if row["score"] > 0),
        "output_bytes": output.stat().st_size,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(__file__).parent / "data" / "famteb",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).parent / "data" / "famteb" / "subset.json",
    )
    parser.add_argument("--queries", type=int, default=60)
    parser.add_argument("--negatives", type=int, default=340)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    print(json.dumps(build_subset(
        args.data_dir,
        args.output,
        num_queries=args.queries,
        negatives=args.negatives,
        seed=args.seed,
    ), ensure_ascii=False))


if __name__ == "__main__":
    main()
