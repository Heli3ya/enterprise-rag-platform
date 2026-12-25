"""
Subtask 1 — Multi-hop RAG vs GraphRAG comparison with RAGAS metrics.

Runs every question in a Persian multi-hop dataset through two pipelines
that share the same LLM, prompt template, top-k and scorer:

* ``rag``      — production hybrid retrieval only
* ``graphrag`` — hybrid + routed graph evidence (local / global), merged
                 and reranked exactly like ``unified_retrieve``

Each pipeline answer is scored with the platform's RAGAS-equivalent
metrics (Context Precision, Faithfulness, Answer Relevancy) and the
benchmark-specific multi-document coverage (did the retrieved contexts
include every document the question needs?).

Usage (inside the ai_service container)::

    python -m evaluation.compare \\
        --tenant-id 10 --department-id 14 \\
        --dataset /app/benchmarks/multihop/questions.jsonl \\
        --output-dir /app/benchmarks/results \\
        --answer-mode llm --max-tokens 96
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .dataset import EvalSample, load_dataset
from .graph_retrieval import retrieve_graph
from .metrics import score_sample
from .prompt import build_rag_prompt
from .retrieval import format_contexts, retrieve


DEFAULT_METRICS = ("context_precision", "faithfulness", "answer_relevancy")
MODES = ("rag", "graphrag")


def load_benchmark(path):
    """Load the benchmark JSONL keeping the routing and document fields."""

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Benchmark dataset not found: {path}")

    rows = []
    seen = set()

    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            payload = json.loads(stripped)
            sample_id = str(payload.get("id") or f"q-{line_number}")
            if sample_id in seen:
                raise ValueError(f"Duplicate question id: {sample_id}")
            seen.add(sample_id)
            payload["id"] = sample_id
            rows.append(payload)

    if not rows:
        raise ValueError(f"Benchmark dataset is empty: {path}")

    return rows


def _to_eval_sample(row):
    return EvalSample(
        id=row["id"],
        question=row["question"],
        ground_truth=row.get("ground_truth", ""),
        document=row.get("document", ""),
        tags=tuple(row.get("tags", [])),
    )


def _sentence_split(text):
    import re

    return [
        part.strip()
        for part in re.split(r"(?<=[.!?؟])\s+|\n+", text or "")
        if part.strip()
    ]


def _extractive_answer(question, results, max_sentences=3):
    """Deterministic grounded answer: the most question-relevant sentences."""

    import re

    tokens = {
        token
        for token in re.findall(r"[\w\u0600-\u06FF]+", (question or "").casefold())
        if len(token) >= 3
    }

    scored = []

    for rank, result in enumerate(results[:3]):
        for sentence in _sentence_split(result.get("content", "")):
            words = set(
                re.findall(r"[\w\u0600-\u06FF]+", sentence.casefold())
            )
            overlap = len(tokens & words)
            if overlap:
                scored.append((overlap, -rank, sentence[:280]))

    scored.sort(reverse=True)
    chosen = []
    for _overlap, _neg_rank, sentence in scored:
        if sentence in chosen:
            continue
        chosen.append(sentence)
        if len(chosen) >= max_sentences:
            break

    if not chosen:
        for result in results[:1]:
            chosen = _sentence_split(result.get("content", ""))[:1]

    return " ".join(chosen).strip()


def _percentile(values, percentile):
    if not values:
        return 0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * percentile
    lower = int(rank)
    upper = min(lower + 1, len(ordered) - 1)
    weight = rank - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _mean(values):
    values = [value for value in values if value is not None]
    if not values:
        return None
    return round(statistics.fmean(values), 4)


class BenchmarkComponents:
    """Model + LLM + DB wiring shared with the evaluation CLI."""

    def __init__(self):
        from db import get_db_connection, release_db_connection
        from main import (
            ENABLE_RERANKER,
            encode_query_cached,
            inference_lock,
            llm_client,
            models,
        )

        models.wait_until_ready()

        def embed(texts):
            model = models.get_embedding_model()
            with inference_lock:
                vectors = model.encode(
                    texts,
                    batch_size=8,
                    show_progress_bar=False,
                    convert_to_numpy=True,
                )
            return vectors.tolist()

        def embed_query(text):
            return list(encode_query_cached(text))

        reranker = None
        if ENABLE_RERANKER:
            def _rerank(query, texts):
                model = models.get_reranker_model()
                with inference_lock:
                    scores = model.predict(
                        [[query, text] for text in texts],
                        show_progress_bar=False,
                    )
                return [float(score) for score in scores]

            reranker = _rerank

        self.embed = embed
        self.embed_query = embed_query
        self.reranker = reranker
        self.llm_client = llm_client
        self.get_connection = get_db_connection
        self.release_connection = release_db_connection


def _answer(components, question, results, args):
    if args.answer_mode == "extractive":
        return _extractive_answer(question, results)

    prompt = build_rag_prompt(question, results)
    return components.llm_client.generate_with_options(
        prompt,
        temperature=0.0,
        max_tokens=args.max_tokens,
        timeout=args.llm_timeout,
    )


async def _run_mode(
    components,
    connection,
    row,
    mode,
    *,
    tenant_id,
    department_id,
    top_k,
    metrics,
    args,
):
    sample = _to_eval_sample(row)
    started = time.monotonic()
    entry = {
        "id": sample.id,
        "mode": mode,
        "route": row.get("route", "local_graph"),
        "question": sample.question,
        "ground_truth": sample.ground_truth,
        "required_documents": row.get("required_documents", []),
        "answer": "",
        "contexts": [],
        "scores": {},
        "doc_recall": None,
        "all_required_documents": None,
        "retrieved_documents": [],
        "trace": {},
        "latency_ms": {},
        "error": None,
    }

    try:
        retrieval_started = time.monotonic()

        if mode == "rag":
            results = retrieve(
                connection,
                sample.question,
                tenant_id=tenant_id,
                department_ids=[department_id],
                limit=top_k,
                embed_query=components.embed_query,
                rerank=components.reranker,
            )
            trace = {"route": "hybrid"}
        else:
            results, trace = await retrieve_graph(
                connection,
                sample.question,
                tenant_id=tenant_id,
                department_ids=[department_id],
                limit=top_k,
                embed_query=components.embed_query,
                rerank=components.reranker,
                route=row.get("route"),
                hops=row.get("hops"),
            )

        retrieval_ms = int((time.monotonic() - retrieval_started) * 1000)
        entry["trace"] = trace
        entry["contexts"] = [
            {
                "chunk_id": item["chunk_id"],
                "document_id": item.get("document_id"),
                "document_title": item.get("document_title", ""),
                "chunk_index": item.get("chunk_index"),
                "source": item.get("source", "hybrid"),
                "score": round(float(item.get("score", 0.0)), 4),
                "rerank_score": (
                    round(float(item["rerank_score"]), 4)
                    if "rerank_score" in item
                    else None
                ),
                "preview": (item.get("content") or "")[:200],
            }
            for item in results
        ]

        required = row.get("required_documents", [])
        retrieved_documents = []
        for item in results:
            title = item.get("document_title")
            if title and title not in retrieved_documents:
                retrieved_documents.append(title)
        entry["retrieved_documents"] = retrieved_documents
        if required:
            found = [title for title in required if title in retrieved_documents]
            entry["doc_recall"] = round(len(found) / len(required), 4)
            entry["all_required_documents"] = len(found) == len(required)

        if not results:
            entry["error"] = "No documents were retrieved for this question."
            entry["latency_ms"] = {
                "retrieval": retrieval_ms,
                "generation": 0,
                "scoring": 0,
                "total": int((time.monotonic() - started) * 1000),
            }
            return entry

        contexts = format_contexts(results)

        generation_started = time.monotonic()
        answer = _answer(components, sample.question, results, args)
        generation_ms = int((time.monotonic() - generation_started) * 1000)
        entry["answer"] = answer

        scoring_started = time.monotonic()
        scored = score_sample(
            sample,
            answer,
            contexts,
            metrics=metrics,
            judge=None,
            embedder=components.embed,
            llm_decomposition=False,
        )
        entry["scores"] = {
            name: result.to_dict() for name, result in scored.items()
        }
        scoring_ms = int((time.monotonic() - scoring_started) * 1000)

        entry["latency_ms"] = {
            "retrieval": retrieval_ms,
            "generation": generation_ms,
            "scoring": scoring_ms,
            "total": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
        entry["latency_ms"] = {
            "total": int((time.monotonic() - started) * 1000),
        }

    return entry


def _aggregate(entries, metrics):
    valid = [entry for entry in entries if not entry.get("error")]

    def score_values(metric):
        return [
            entry["scores"][metric]["score"]
            for entry in valid
            if metric in entry.get("scores", {})
        ]

    def metric_methods(metric):
        return sorted(
            {
                entry["scores"][metric].get("method", "")
                for entry in valid
                if metric in entry.get("scores", {})
            }
            - {""}
        )

    aggregate = {
        "samples": len(entries),
        "scored_samples": len(valid),
        "errors": len(entries) - len(valid),
        "metrics": {
            metric: {
                "mean": _mean(score_values(metric)),
                "method": metric_methods(metric),
                "count": len(score_values(metric)),
            }
            for metric in metrics
        },
        "doc_recall": _mean([entry.get("doc_recall") for entry in valid]),
        "all_required_documents_rate": _mean(
            [
                1.0 if entry.get("all_required_documents") else 0.0
                for entry in valid
                if entry.get("all_required_documents") is not None
            ]
        ),
        "latency_ms": {
            "retrieval_p50": round(
                _percentile(
                    [entry["latency_ms"].get("retrieval", 0) for entry in valid],
                    0.5,
                )
            ),
            "retrieval_p95": round(
                _percentile(
                    [entry["latency_ms"].get("retrieval", 0) for entry in valid],
                    0.95,
                )
            ),
            "total_p95": round(
                _percentile(
                    [entry["latency_ms"].get("total", 0) for entry in valid],
                    0.95,
                )
            ),
        },
    }

    return aggregate


def _fmt(value, digits=3):
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def _write_markdown(path, report):
    lines = []
    lines.append("# گزارش مقایسه RAG عادی با GraphRAG (RAGAS)")
    lines.append("")
    lines.append(f"- تاریخ اجرا: {report['meta']['generated_at']}")
    lines.append(f"- دیتاست: `{report['meta']['dataset']}` ({report['meta']['questions']} پرسش)")
    lines.append(
        f"- دامنه: tenant_id={report['meta']['tenant_id']}, "
        f"department_id={report['meta']['department_id']}, top_k={report['meta']['top_k']}"
    )
    lines.append(
        f"- حالت پاسخ: `{report['meta']['answer_mode']}`، "
        f"معیارها: {', '.join(report['meta']['metrics'])}"
    )
    lines.append("")
    lines.append("## خلاصه کلی")
    lines.append("")
    header = "| حالت | " + " | ".join(report["meta"]["metrics"]) + " | doc_recall | همه اسناد لازم | P95 بازیابی (ms) | خطا |"
    lines.append(header)
    lines.append("|" + "---|" * (len(report["meta"]["metrics"]) + 5))
    for mode in report["meta"]["modes"]:
        agg = report["overall"][mode]
        cells = [mode]
        for metric in report["meta"]["metrics"]:
            cells.append(_fmt(agg["metrics"][metric]["mean"]))
        cells.append(_fmt(agg["doc_recall"]))
        cells.append(_fmt(agg["all_required_documents_rate"]))
        cells.append(str(agg["latency_ms"]["retrieval_p95"]))
        cells.append(str(agg["errors"]))
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    if "rag" in report["overall"] and "graphrag" in report["overall"]:
        lines.append("## اختلاف GraphRAG نسبت به RAG")
        lines.append("")
        lines.append("| معیار | RAG | GraphRAG | اختلاف |")
        lines.append("|---|---|---|---|")
        rag = report["overall"]["rag"]
        graph = report["overall"]["graphrag"]
        for metric in report["meta"]["metrics"]:
            left = rag["metrics"][metric]["mean"]
            right = graph["metrics"][metric]["mean"]
            delta = (
                round(right - left, 4)
                if left is not None and right is not None
                else None
            )
            lines.append(
                f"| {metric} | {_fmt(left)} | {_fmt(right)} | {_fmt(delta)} |"
            )
        left = rag["doc_recall"]
        right = graph["doc_recall"]
        delta = round(right - left, 4) if left is not None and right is not None else None
        lines.append(f"| doc_recall | {_fmt(left)} | {_fmt(right)} | {_fmt(delta)} |")
        lines.append("")

    lines.append("## تفکیک بر اساس مسیر گراف")
    lines.append("")
    for route, modes in report.get("by_route", {}).items():
        lines.append(f"### {route}")
        lines.append("")
        lines.append("| حالت | " + " | ".join(report["meta"]["metrics"]) + " | doc_recall | نمونه |")
        lines.append("|" + "---|" * (len(report["meta"]["metrics"]) + 3))
        for mode in report["meta"]["modes"]:
            agg = modes.get(mode)
            if not agg:
                continue
            cells = [mode]
            for metric in report["meta"]["metrics"]:
                cells.append(_fmt(agg["metrics"][metric]["mean"]))
            cells.append(_fmt(agg["doc_recall"]))
            cells.append(str(agg["samples"]))
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    lines.append("## جزئیات هر پرسش")
    lines.append("")
    lines.append("| شناسه | مسیر | " + " | ".join(f"{m} (RAG / Graph)" for m in report["meta"]["metrics"]) + " | doc_recall (RAG / Graph) |")
    lines.append("|" + "---|" * (len(report["meta"]["metrics"]) + 3))
    for question in report["questions"]:
        cells = [question["id"], question["route"]]
        for metric in report["meta"]["metrics"]:
            left = question["modes"].get("rag", {}).get("scores", {}).get(metric, {}).get("score")
            right = question["modes"].get("graphrag", {}).get("scores", {}).get(metric, {}).get("score")
            cells.append(f"{_fmt(left, 2)} / {_fmt(right, 2)}")
        left = question["modes"].get("rag", {}).get("doc_recall")
        right = question["modes"].get("graphrag", {}).get("doc_recall")
        cells.append(f"{_fmt(left, 2)} / {_fmt(right, 2)}")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Compare plain RAG with GraphRAG on a multi-hop dataset."
    )
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--department-id", type=int, required=True)
    parser.add_argument(
        "--dataset",
        default="/app/benchmarks/multihop/questions.jsonl",
    )
    parser.add_argument(
        "--output-dir",
        default="/app/benchmarks/results",
    )
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--question-ids", default="")
    parser.add_argument("--modes", default=",".join(MODES))
    parser.add_argument(
        "--metrics",
        default=",".join(DEFAULT_METRICS),
    )
    parser.add_argument(
        "--answer-mode",
        choices=("llm", "extractive"),
        default="llm",
    )
    parser.add_argument("--max-tokens", type=int, default=96)
    parser.add_argument("--llm-timeout", type=float, default=300.0)
    parser.add_argument(
        "--report-name",
        default="graphrag_vs_rag_ragas",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Reuse completed (question, mode) entries from the checkpoint file.",
    )
    return parser


async def run(args):
    from graph import close_graph, start_graph

    rows = load_benchmark(args.dataset)
    if args.question_ids:
        wanted = {item.strip() for item in args.question_ids.split(",") if item.strip()}
        rows = [row for row in rows if row["id"] in wanted]
    if args.limit > 0:
        rows = rows[: args.limit]

    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    metrics = [metric.strip() for metric in args.metrics.split(",") if metric.strip()]
    for mode in modes:
        if mode not in MODES:
            raise ValueError(f"Unknown mode: {mode}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = output_dir / f"{args.report_name}.entries.jsonl"

    completed = {}
    if args.resume and checkpoint_path.exists():
        for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = json.loads(line)
            # A failed entry (LLM timeout, transient DB error) is not a
            # finished sample: keep it out of `completed` so `--resume`
            # retries it instead of freezing a zero score into the report.
            if entry.get("error"):
                continue
            completed[(entry["id"], entry["mode"])] = entry

    components = BenchmarkComponents()
    connection = components.get_connection()

    await start_graph()
    entries = []
    started = time.monotonic()

    try:
        for row in rows:
            for mode in modes:
                key = (row["id"], mode)
                if key in completed:
                    entry = completed[key]
                else:
                    entry = await _run_mode(
                        components,
                        connection,
                        row,
                        mode,
                        tenant_id=args.tenant_id,
                        department_id=args.department_id,
                        top_k=args.top_k,
                        metrics=metrics,
                        args=args,
                    )
                    with checkpoint_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                entries.append(entry)
                score_text = " ".join(
                    f"{metric}={_fmt(entry['scores'].get(metric, {}).get('score'), 2)}"
                    for metric in metrics
                )
                print(
                    f"[{entry['id']}][{mode}] route={entry['route']} "
                    f"doc_recall={_fmt(entry.get('doc_recall'), 2)} {score_text} "
                    f"error={entry.get('error')}",
                    flush=True,
                )
    finally:
        try:
            connection.close()
        except Exception:
            pass
        await close_graph()

    overall = {
        mode: _aggregate(
            [entry for entry in entries if entry["mode"] == mode],
            metrics,
        )
        for mode in modes
    }

    by_route = {}
    for route in sorted({row.get("route", "local_graph") for row in rows}):
        route_ids = {row["id"] for row in rows if row.get("route", "local_graph") == route}
        by_route[route] = {
            mode: _aggregate(
                [
                    entry
                    for entry in entries
                    if entry["mode"] == mode and entry["id"] in route_ids
                ],
                metrics,
            )
            for mode in modes
        }

    questions = []
    for row in rows:
        question = {
            "id": row["id"],
            "route": row.get("route", "local_graph"),
            "question": row["question"],
            "required_documents": row.get("required_documents", []),
            "modes": {},
        }
        for mode in modes:
            match = next(
                (
                    entry
                    for entry in entries
                    if entry["id"] == row["id"] and entry["mode"] == mode
                ),
                None,
            )
            if match is None:
                continue
            question["modes"][mode] = {
                "scores": match.get("scores", {}),
                "doc_recall": match.get("doc_recall"),
                "retrieved_documents": match.get("retrieved_documents", []),
                "latency_ms": match.get("latency_ms", {}),
                "trace": match.get("trace", {}),
                "error": match.get("error"),
            }
        questions.append(question)

    report = {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "dataset": str(args.dataset),
            "questions": len(rows),
            "tenant_id": args.tenant_id,
            "department_id": args.department_id,
            "top_k": args.top_k,
            "answer_mode": args.answer_mode,
            "max_tokens": args.max_tokens,
            "metrics": metrics,
            "modes": modes,
            "duration_seconds": round(time.monotonic() - started, 1),
            "scoring_backend": "evaluation.metrics (RAGAS-equivalent definitions, judge=None)",
        },
        "overall": overall,
        "by_route": by_route,
        "questions": questions,
        "entries": entries,
    }

    json_path = output_dir / f"{args.report_name}.json"
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    markdown_path = output_dir / f"{args.report_name}.md"
    _write_markdown(markdown_path, report)

    print("")
    print(f"report: {json_path}")
    print(f"markdown: {markdown_path}")
    for mode in modes:
        agg = overall[mode]
        print(
            f"{mode}: "
            + " ".join(
                f"{metric}={_fmt(agg['metrics'][metric]['mean'])}"
                for metric in metrics
            )
            + f" doc_recall={_fmt(agg['doc_recall'])}"
            + f" errors={agg['errors']}"
        )

    return report


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
