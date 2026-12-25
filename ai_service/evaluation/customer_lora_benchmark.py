"""Customer-corpus fine-tuning retrieval benchmark (DKH-13 subtask 2).

Trains a small in-memory LoRA adapter on a deterministic split of the
Persian customer policy test documents (50 docs, 34 multi-hop questions),
then evaluates NDCG@10 / MRR / Recall@10 on the *held-out* questions.

The base and fine-tuned vectors come from the exact same SentenceTransformer
instance: base = ``peft_model.disable_adapter()``, fine-tuned = active LoRA.
This isolates the fine-tuning effect without touching the production DB or
object storage. Run alongside ``evaluation.famteb_benchmark`` for the full
quantitative report.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .famteb_benchmark import evaluate_ranking


def build_pairs(
    corpus: dict[str, str], rows: list[dict[str, Any]], question_ids: set[str]
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for row in rows:
        if row["id"] not in question_ids:
            continue
        for name in row.get("required_documents", []):
            doc_id = str(name).replace(".txt", "")
            if doc_id in corpus:
                pairs.append((row["question"], corpus[doc_id]))
    return pairs


def train_adapter(pairs: list[tuple[str, str]], *, epochs: int = 3, batch_size: int = 4, lr: float = 3e-4):
    import torch
    from peft import LoraConfig, get_peft_model
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.sentence_transformer.losses import (
        MultipleNegativesRankingLoss,
    )

    from lora_training import DEFAULT_BASE_MODEL, detect_target_modules

    torch.set_num_threads(max(1, int(__import__("os").getenv("AI_TORCH_THREADS", "2"))))
    model = SentenceTransformer(DEFAULT_BASE_MODEL, device="cpu")
    model.max_seq_length = min(int(model.max_seq_length), 256)
    auto_model = model[0].auto_model
    peft_model = get_peft_model(
        auto_model,
        LoraConfig(
            r=8,
            lora_alpha=16,
            lora_dropout=0.05,
            target_modules=detect_target_modules(auto_model),
            task_type="FEATURE_EXTRACTION",
            bias="none",
        ),
    )
    model[0].auto_model = peft_model
    loss_fn = MultipleNegativesRankingLoss(model)
    optimizer = torch.optim.AdamW(
        [p for p in peft_model.parameters() if p.requires_grad], lr=lr
    )

    rng = random.Random(42)
    order = list(range(len(pairs)))
    steps = 0
    loss_total = 0.0
    peft_model.train()
    for _ in range(epochs):
        rng.shuffle(order)
        for start in range(0, len(order), batch_size):
            batch_idx = order[start : start + batch_size]
            if len(batch_idx) < 2:
                continue
            batch = [pairs[i] for i in batch_idx]
            features = [
                model.preprocess([item[0] for item in batch]),
                model.preprocess([item[1] for item in batch]),
            ]
            labels = torch.arange(len(batch))
            loss = loss_fn(features, labels)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            loss_total += float(loss.detach())
            steps += 1

    peft_model.eval()
    return model, peft_model, {
        "base_model_name": DEFAULT_BASE_MODEL,
        "train_pairs": len(pairs),
        "epochs": epochs,
        "batch_size": batch_size,
        "learning_rate": lr,
        "steps": steps,
        "train_loss": round(loss_total / max(1, steps), 6),
        "trainable_params": sum(
            p.numel() for p in peft_model.parameters() if p.requires_grad
        ),
    }


def _encode(model, peft_model, texts: list[str], *, use_adapter: bool) -> np.ndarray:
    import torch

    with torch.no_grad():
        if use_adapter:
            vectors = model.encode(
                texts,
                batch_size=8,
                show_progress_bar=False,
                convert_to_numpy=True,
                normalize_embeddings=True,
            )
        else:
            with peft_model.disable_adapter():
                vectors = model.encode(
                    texts,
                    batch_size=8,
                    show_progress_bar=False,
                    convert_to_numpy=True,
                    normalize_embeddings=True,
                )
    return np.asarray(vectors, dtype=np.float32)


def run(corpus_dir: Path, questions_path: Path, *, train_ratio: float = 0.7) -> dict[str, Any]:
    corpus = {
        path.stem: path.read_text(encoding="utf-8").strip()
        for path in sorted(corpus_dir.glob("*.txt"))
    }
    rows = [
        json.loads(line)
        for line in questions_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    ids = [row["id"] for row in rows]
    rng = random.Random(42)
    shuffled = list(ids)
    rng.shuffle(shuffled)
    split = int(len(shuffled) * train_ratio)
    train_ids = set(shuffled[:split])
    heldout = [row for row in rows if row["id"] not in train_ids]
    pairs = build_pairs(corpus, rows, train_ids)

    started = time.perf_counter()
    model, peft_model, training_meta = train_adapter(pairs)
    training_meta["train_seconds"] = round(time.perf_counter() - started, 2)

    doc_ids = list(corpus.keys())
    doc_texts = [corpus[doc_id] for doc_id in doc_ids]
    query_ids = [row["id"] for row in heldout]
    query_texts = [row["question"] for row in heldout]
    qrels = {
        row["id"]: {
            str(name).replace(".txt", ""): 1.0
            for name in row.get("required_documents", [])
            if str(name).replace(".txt", "") in corpus
        }
        for row in heldout
    }

    scores: dict[str, Any] = {}
    for label, use_adapter in (("base", False), ("fine_tuned", True)):
        doc_vectors = _encode(model, peft_model, doc_texts, use_adapter=use_adapter)
        query_vectors = _encode(model, peft_model, query_texts, use_adapter=use_adapter)
        similarity = query_vectors @ doc_vectors.T
        ranking = {
            qid: [doc_ids[i] for i in np.argsort(-similarity[row])]
            for row, qid in enumerate(query_ids)
        }
        scores[label] = {
            "model_name": "tenant-customer-lora-v1"
            if use_adapter
            else training_meta["base_model_name"],
            "metrics": evaluate_ranking(qrels, ranking, k=10),
            "ranking_by_query": ranking,
        }

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset": "customer_multihop_heldout",
        "corpus_documents": len(doc_ids),
        "train_questions": len(train_ids),
        "heldout_questions": len(heldout),
        "training": training_meta,
        "scores": scores,
    }


def render_markdown(report: dict[str, Any]) -> str:
    base = report["scores"]["base"]["metrics"]
    tuned = report["scores"]["fine_tuned"]["metrics"]
    return "\n".join(
        [
            "# بنچمارک Fine-tuned اختصاصی روی اسناد تست مشتری",
            "",
            f"- تاریخ اجرا: `{report['generated_at']}`",
            f"- اسناد مشتری: {report['corpus_documents']} سند سیاست فارسی",
            f"- تقسیم پرسش‌ها: {report['train_questions']} آموزش / "
            f"{report['heldout_questions']} نگهداری‌شده (held-out)",
            f"- زوج‌های آموزشی: {report['training']['train_pairs']}، "
            f"{report['training']['steps']} گام، loss={report['training']['train_loss']:.4f}",
            "",
            "| مدل | NDCG@10 | MRR | Recall@10 |",
            "|---|---|---|---|",
            f"| Base (`{report['scores']['base']['model_name']}`) | "
            f"{base['ndcg_at_10']:.4f} | {base['mrr']:.4f} | {base['recall_at_10']:.4f} |",
            f"| Fine-tuned (`{report['scores']['fine_tuned']['model_name']}`) | "
            f"{tuned['ndcg_at_10']:.4f} | {tuned['mrr']:.4f} | {tuned['recall_at_10']:.4f} |",
            f"| **اختلاف** | **{tuned['ndcg_at_10'] - base['ndcg_at_10']:+.4f}** | "
            f"**{tuned['mrr'] - base['mrr']:+.4f}** | "
            f"**{tuned['recall_at_10'] - base['recall_at_10']:+.4f}** |",
            "",
            "مدل Fine-tuned به‌صورت درون‌حافظه‌ای (in-memory LoRA) روی همان "
            "وزن‌های پایه آموزش دیده و ارزیابی فقط روی پرسش‌های held-out انجام شده است؛ "
            "بدون نشت داده از پرسش‌های ارزیابی به آموزش.",
            "",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus-dir", type=Path, default=Path("benchmarks/multihop/corpus"))
    parser.add_argument("--questions", type=Path, default=Path("benchmarks/multihop/questions.jsonl"))
    parser.add_argument("--output-dir", type=Path, default=Path("benchmarks/results"))
    args = parser.parse_args()
    report = run(args.corpus_dir, args.questions)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "customer_finetune_retrieval.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (args.output_dir / "customer_finetune_retrieval.md").write_text(
        render_markdown(report), encoding="utf-8"
    )
    print(render_markdown(report))


if __name__ == "__main__":
    main()
