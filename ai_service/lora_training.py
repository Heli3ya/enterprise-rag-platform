"""Subtask 2 (DKH-12): lightweight LoRA training for tenant embeddings.

The base embedding model is loaded read-only and frozen; PEFT attaches a
small LoRA adapter to its attention projections. Training uses
`sentence_transformers` with `MultipleNegativesRankingLoss`, which treats
the other positives in a batch as in-batch negatives and also accepts the
hard negatives mined in subtask 1.

Only adapter files (`adapter_config.json`, `adapter_model.safetensors`)
are written to object storage under a versioned prefix. The base model
weights are never modified or re-uploaded.

Heavy imports (torch, sentence_transformers, peft) are deliberately lazy
so unit tests and the Django test runner can import this module without a
multi-gigabyte ML stack installed.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import random
import tempfile
from pathlib import Path

from object_storage import get_text, put_bytes, put_text


DEFAULT_BASE_MODEL = os.getenv(
    "EMBEDDING_MODEL_NAME",
    "intfloat/multilingual-e5-small",
)


class TrainingError(RuntimeError):
    pass


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def detect_target_modules(auto_model) -> list[str] | str:
    """Pick LoRA target projections present in the base transformer."""

    configured = os.getenv("AI_LORA_TARGET_MODULES", "").strip()
    if configured:
        return [item.strip() for item in configured.split(",") if item.strip()]

    names = [name for name, _ in auto_model.named_modules()]
    preferred = ["query", "key", "value", "dense"]
    targets = [
        candidate
        for candidate in preferred
        if any(name.endswith(candidate) for name in names)
    ]
    if targets:
        return targets

    return "all-linear"


def parse_dataset_jsonl(text: str) -> list[dict]:
    """Parse the standard dataset JSONL into validated rows."""

    rows = []
    for line_number, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise TrainingError(
                f"Dataset line {line_number} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(item, dict):
            raise TrainingError(f"Dataset line {line_number} must be an object.")

        anchor = str(item.get("anchor") or "").strip()
        positive = str(item.get("positive") or "").strip()
        if not anchor or not positive:
            continue

        negatives = item.get("negatives") or []
        if isinstance(negatives, str):
            negatives = [negatives]
        negatives = [
            str(value).strip()
            for value in negatives
            if str(value).strip() and str(value).strip() != positive
        ]

        rows.append(
            {
                "anchor": anchor,
                "positive": positive,
                "negatives": negatives[:3],
                "source": item.get("source") or "unknown",
            }
        )

    if len(rows) < 2:
        raise TrainingError(
            "At least two (anchor, positive) pairs are required to train an adapter."
        )

    return rows


def _build_batches(rows: list[dict], batch_size: int):
    shuffled = list(rows)
    random.Random(20261223).shuffle(shuffled)
    batches = []
    for start in range(0, len(shuffled), max(1, batch_size)):
        batches.append(shuffled[start:start + max(1, batch_size)])
    return batches


def _negative_for(batch: list[dict], index: int) -> str:
    row = batch[index]
    for negative in row.get("negatives") or []:
        if negative and negative != row["positive"]:
            return negative

    # In-batch negatives already exist in MNR; giving a real third column
    # keeps the triplet shape consistent when a row has no mined negative.
    for offset in range(1, len(batch)):
        candidate = batch[(index + offset) % len(batch)]["positive"]
        if candidate != row["positive"]:
            return candidate
    return row["positive"]


def _adapter_prefix(tenant_id: int, version: int) -> str:
    return f"tenants/{int(tenant_id)}/adapters/v{int(version)}"


def train_lora_adapter(
    *,
    tenant_id: int,
    version: int,
    dataset_key: str,
    base_model_name: str | None = None,
    epochs: int | None = None,
    learning_rate: float | None = None,
    lora_r: int | None = None,
) -> dict:
    """Train one LoRA adapter and store its versioned files in object storage."""

    # Lazy heavy imports: keeping the module importable is required by the
    # unit tests that run without torch/sentence-transformers.
    import torch
    from peft import LoraConfig, get_peft_model
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.sentence_transformer.losses import (
        MultipleNegativesRankingLoss,
    )

    try:
        threads = int(os.getenv("AI_TORCH_THREADS", "2"))
        torch.set_num_threads(max(1, threads))
    except Exception:
        pass

    train_text = get_text(f"{dataset_key.rstrip('/')}/train.jsonl")
    rows = parse_dataset_jsonl(train_text)

    try:
        val_text = get_text(f"{dataset_key.rstrip('/')}/val.jsonl")
    except Exception:
        val_text = ""
    val_rows = []
    if val_text.strip():
        try:
            val_rows = parse_dataset_jsonl(val_text)
        except TrainingError:
            val_rows = []

    base_model_name = base_model_name or DEFAULT_BASE_MODEL
    epochs = int(epochs if epochs is not None else _env_int("AI_LORA_EPOCHS", 1))
    learning_rate = float(
        learning_rate
        if learning_rate is not None
        else _env_float("AI_LORA_LEARNING_RATE", 2e-4)
    )
    lora_r = int(lora_r if lora_r is not None else _env_int("AI_LORA_R", 8))
    lora_alpha = _env_int("AI_LORA_ALPHA", max(8, lora_r * 2))
    lora_dropout = _env_float("AI_LORA_DROPOUT", 0.05)
    batch_size = max(1, _env_int("AI_LORA_BATCH_SIZE", 2))
    max_steps = _env_int("AI_LORA_MAX_STEPS", 40)
    max_length = _env_int("AI_LORA_MAX_LENGTH", 256)

    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = SentenceTransformer(base_model_name, device=device)
    try:
        model.max_seq_length = min(int(model.max_seq_length), max_length)
    except Exception:
        pass

    auto_model = model[0].auto_model
    targets = detect_target_modules(auto_model)
    peft_config = LoraConfig(
        r=lora_r,
        lora_alpha=lora_alpha,
        lora_dropout=lora_dropout,
        target_modules=targets,
        task_type="FEATURE_EXTRACTION",
        bias="none",
    )
    peft_model = get_peft_model(auto_model, peft_config)
    model[0].auto_model = peft_model
    trainable_params = sum(
        parameter.numel()
        for parameter in peft_model.parameters()
        if parameter.requires_grad
    )
    total_params = sum(parameter.numel() for parameter in peft_model.parameters())

    loss_function = MultipleNegativesRankingLoss(model)
    optimizer = torch.optim.AdamW(
        [p for p in peft_model.parameters() if p.requires_grad],
        lr=learning_rate,
    )

    batches = _build_batches(rows, batch_size)
    steps = 0
    loss_total = 0.0
    peft_model.train()

    try:
        for _ in range(max(1, epochs)):
            for batch in batches:
                if max_steps > 0 and steps >= max_steps:
                    break
                anchors = [row["anchor"] for row in batch]
                positives = [row["positive"] for row in batch]
                negatives = [
                    _negative_for(batch, index)
                    for index in range(len(batch))
                ]
                features = [
                    model.preprocess(anchors),
                    model.preprocess(positives),
                    model.preprocess(negatives),
                ]
                labels = torch.arange(len(batch))
                loss = loss_function(features, labels)
                optimizer.zero_grad()
                loss.backward()
                optimizer.step()
                loss_total += float(loss.detach())
                steps += 1
            if max_steps > 0 and steps >= max_steps:
                break
    except Exception as exc:
        raise TrainingError(f"LoRA training failed: {exc}") from exc

    peft_model.eval()
    metrics = {
        "train_loss": round(loss_total / max(1, steps), 6),
        "steps": steps,
        "epochs": epochs,
        "pairs": len(rows),
        "val_pairs": len(val_rows),
        "trainable_params": int(trainable_params),
        "total_params": int(total_params),
        "trainable_ratio": round(trainable_params / max(1, total_params), 6),
        "lora_r": lora_r,
        "lora_alpha": lora_alpha,
        "target_modules": targets if isinstance(targets, str) else ",".join(targets),
        "base_model_name": base_model_name,
    }

    if val_rows:
        try:
            anchors = [row["anchor"] for row in val_rows]
            positives = [row["positive"] for row in val_rows]
            anchor_vectors = model.encode(
                anchors,
                batch_size=8,
                show_progress_bar=False,
                normalize_embeddings=True,
            )
            positive_vectors = model.encode(
                positives,
                batch_size=8,
                show_progress_bar=False,
                normalize_embeddings=True,
            )
            import numpy as np

            cosine = float(
                np.mean(np.sum(anchor_vectors * positive_vectors, axis=1))
            )
            metrics["val_positive_cosine"] = round(cosine, 6)
        except Exception:
            pass

    with tempfile.TemporaryDirectory(prefix="rag-lora-") as temp_dir:
        peft_model.save_pretrained(temp_dir)
        files = {}
        for name in ("adapter_config.json", "adapter_model.safetensors"):
            path = Path(temp_dir) / name
            if path.is_file():
                files[name] = path.read_bytes()

        if "adapter_model.safetensors" not in files:
            raise TrainingError(
                "LoRA training finished but no adapter weights were produced."
            )

        prefix = _adapter_prefix(tenant_id, version)
        for name, content in files.items():
            content_type = (
                "application/json"
                if name.endswith(".json")
                else "application/octet-stream"
            )
            put_bytes(f"{prefix}/{name}", content, content_type=content_type)

        adapter_sha256 = hashlib.sha256(
            files["adapter_model.safetensors"]
        ).hexdigest()

        manifest = {
            "tenant_id": int(tenant_id),
            "version": int(version),
            "base_model_name": base_model_name,
            "dataset_key": dataset_key,
            "adapter_sha256": adapter_sha256,
            "metrics": metrics,
            "files": sorted(files),
        }
        put_text(
            f"{prefix}/manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )

    result = {
        "tenant_id": int(tenant_id),
        "version": int(version),
        "base_model_name": base_model_name,
        "adapter_key": prefix,
        "adapter_sha256": adapter_sha256,
        "metrics": metrics,
        "adapter_bytes": len(files["adapter_model.safetensors"]),
    }

    try:
        del model
        del peft_model
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass

    return result
