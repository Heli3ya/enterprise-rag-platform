"""DKH-12 subtask 2 — LoRA training pipeline helpers and storage contract."""

import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import lora_training
import object_storage


class DatasetParsingTests(unittest.TestCase):
    def test_parse_jsonl_keeps_valid_rows_and_cleans_negatives(self):
        text = "\n".join(
            [
                json.dumps(
                    {
                        "anchor": "مرخصی چند روز است؟",
                        "positive": "بیست روز",
                        "negatives": ["بیست روز", "پانزده روز", "  ", "سی روز"],
                        "source": "synthetic",
                    },
                    ensure_ascii=False,
                ),
                "",
                json.dumps(
                    {"anchor": "ساعت کاری؟", "positive": "هشت ساعت"},
                    ensure_ascii=False,
                ),
                json.dumps({"anchor": "", "positive": "بدون پرسش"}),
            ]
        )

        rows = lora_training.parse_dataset_jsonl(text)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["negatives"], ["پانزده روز", "سی روز"])
        self.assertEqual(rows[0]["source"], "synthetic")
        self.assertEqual(rows[1]["negatives"], [])
        self.assertEqual(rows[1]["source"], "unknown")

    def test_parse_jsonl_rejects_bad_json_and_tiny_datasets(self):
        with self.assertRaises(lora_training.TrainingError):
            lora_training.parse_dataset_jsonl("{not json}")

        with self.assertRaises(lora_training.TrainingError):
            lora_training.parse_dataset_jsonl(
                json.dumps({"anchor": "q", "positive": "p"})
            )


class TargetModuleTests(unittest.TestCase):
    def test_detect_prefers_known_attention_projections(self):
        class FakeModel:
            def named_modules(self):
                return [
                    ("", object()),
                    ("encoder.layer.0.attention.self.query", object()),
                    ("encoder.layer.0.attention.self.key", object()),
                    ("encoder.layer.0.attention.self.value", object()),
                    ("encoder.layer.0.attention.output.dense", object()),
                ]

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AI_LORA_TARGET_MODULES", None)
            self.assertEqual(
                lora_training.detect_target_modules(FakeModel()),
                ["query", "key", "value", "dense"],
            )

    def test_detect_falls_back_to_all_linear_and_honours_env(self):
        class NoKnownModel:
            def named_modules(self):
                return [("", object()), ("linear", object())]

        with patch.dict(os.environ, {"AI_LORA_TARGET_MODULES": ""}):
            self.assertEqual(
                lora_training.detect_target_modules(NoKnownModel()),
                "all-linear",
            )
        with patch.dict(os.environ, {"AI_LORA_TARGET_MODULES": "q_proj, v_proj"}):
            self.assertEqual(
                lora_training.detect_target_modules(NoKnownModel()),
                ["q_proj", "v_proj"],
            )


class BatchTests(unittest.TestCase):
    def test_negative_prefers_explicit_then_in_batch(self):
        batch = [
            {"positive": "p1", "negatives": ["n1"]},
            {"positive": "p2", "negatives": []},
        ]
        self.assertEqual(lora_training._negative_for(batch, 0), "n1")
        self.assertEqual(lora_training._negative_for(batch, 1), "p1")
        self.assertEqual(
            lora_training._negative_for([{"positive": "only", "negatives": []}], 0),
            "only",
        )


class _FakeLoss:
    def __init__(self, value=0.25):
        self.value = value

    def detach(self):
        return self

    def backward(self):
        pass

    def __float__(self):
        return float(self.value)


class _FakeParam:
    def __init__(self, numel, requires_grad):
        self._numel = numel
        self.requires_grad = requires_grad

    def numel(self):
        return self._numel


class _FakeOptimizer:
    def __init__(self, params, lr):
        self.params = params
        self.lr = lr
        self.steps = 0

    def zero_grad(self):
        pass

    def step(self):
        self.steps += 1


class _FakePeftModel:
    def __init__(self, auto_model, config):
        self.auto_model = auto_model
        self.config = config
        self.trained = False
        self.saved_dir = None

    def parameters(self):
        return [_FakeParam(334848, True), _FakeParam(1000000, False)]

    def train(self):
        self.trained = True

    def eval(self):
        pass

    def save_pretrained(self, directory):
        self.saved_dir = directory
        Path(directory).mkdir(parents=True, exist_ok=True)
        (Path(directory) / "adapter_config.json").write_text(
            json.dumps({"r": self.config["r"], "target_modules": self.config["target_modules"]}),
            encoding="utf-8",
        )
        (Path(directory) / "adapter_model.safetensors").write_bytes(
            b"fake-safetensors-weights"
        )


class _FakeLoraConfig(dict):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)


class _FakeAutoModel:
    def named_modules(self):
        return [("", object()), ("projection", object())]


class _FakeBackbone:
    def __init__(self):
        self.auto_model = _FakeAutoModel()


class _FakeSentenceTransformer:
    last_instance = None

    def __init__(self, base_model_name, device="cpu"):
        self.base_model_name = base_model_name
        self.device = device
        self.max_seq_length = 512
        self._backbone = _FakeBackbone()
        _FakeSentenceTransformer.last_instance = self

    def __getitem__(self, index):
        return self._backbone

    def preprocess(self, texts):
        return list(texts)


def _fake_heavy_modules():
    fake_torch = types.ModuleType("torch")
    fake_torch.set_num_threads = lambda value: None
    fake_torch.cuda = types.SimpleNamespace(
        is_available=lambda: False,
        empty_cache=lambda: None,
    )
    fake_torch.optim = types.SimpleNamespace(AdamW=_FakeOptimizer)
    fake_torch.arange = lambda n: list(range(n))

    fake_peft = types.ModuleType("peft")
    fake_peft.LoraConfig = _FakeLoraConfig
    fake_peft.get_peft_model = lambda auto_model, config: _FakePeftModel(
        auto_model, config
    )

    fake_st = types.ModuleType("sentence_transformers")
    fake_st.__path__ = []
    fake_st.SentenceTransformer = _FakeSentenceTransformer
    fake_st_pkg = types.ModuleType("sentence_transformers.sentence_transformer")
    fake_st_pkg.__path__ = []
    fake_losses = types.ModuleType(
        "sentence_transformers.sentence_transformer.losses"
    )

    class _FakeLossFn:
        def __init__(self, model):
            self.model = model
            self.calls = 0

        def __call__(self, features, labels):
            self.calls += 1
            return _FakeLoss(0.5)

    fake_losses.MultipleNegativesRankingLoss = _FakeLossFn
    return {
        "torch": fake_torch,
        "peft": fake_peft,
        "sentence_transformers": fake_st,
        "sentence_transformers.sentence_transformer": fake_st_pkg,
        "sentence_transformers.sentence_transformer.losses": fake_losses,
    }


class TrainingUploadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.storage_dir = self._tmp.name
        self._env = patch.dict(
            os.environ,
            {
                "OBJECT_STORAGE_BACKEND": "local",
                "LOCAL_OBJECT_STORAGE_DIR": self.storage_dir,
                "AI_LORA_BATCH_SIZE": "2",
                "AI_LORA_MAX_STEPS": "10",
                "AI_LORA_EPOCHS": "1",
            },
        )
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_train_writes_versioned_adapter_and_never_touches_base_model(self):
        dataset_key = "tenants/5/datasets/v2"
        rows = [
            {"anchor": "q1", "positive": "p1", "negatives": ["n1"], "source": "synthetic"},
            {"anchor": "q2", "positive": "p2", "negatives": [], "source": "feedback_positive"},
            {"anchor": "q3", "positive": "p3", "negatives": [], "source": "synthetic"},
            {"anchor": "q4", "positive": "p4", "negatives": ["n4"], "source": "synthetic"},
        ]
        object_storage.put_text(
            f"{dataset_key}/train.jsonl",
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows),
        )

        fake_modules = _fake_heavy_modules()
        with patch.dict(sys.modules, fake_modules):
            result = lora_training.train_lora_adapter(
                tenant_id=5,
                version=2,
                dataset_key=dataset_key,
                base_model_name="intfloat/multilingual-e5-small",
                epochs=1,
                lora_r=8,
            )

        self.assertEqual(result["adapter_key"], "tenants/5/adapters/v2")
        self.assertEqual(result["tenant_id"], 5)
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["base_model_name"], "intfloat/multilingual-e5-small")
        self.assertEqual(result["metrics"]["steps"], 2)
        self.assertEqual(result["metrics"]["pairs"], 4)
        self.assertEqual(result["metrics"]["trainable_params"], 334848)
        self.assertEqual(result["metrics"]["total_params"], 1334848)
        self.assertEqual(result["metrics"]["target_modules"], "all-linear")

        stored_weights = object_storage.get_bytes(
            "tenants/5/adapters/v2/adapter_model.safetensors"
        )
        self.assertEqual(stored_weights, b"fake-safetensors-weights")
        self.assertEqual(
            result["adapter_sha256"], hashlib.sha256(stored_weights).hexdigest()
        )
        self.assertEqual(result["adapter_bytes"], len(stored_weights))

        config = json.loads(
            object_storage.get_text("tenants/5/adapters/v2/adapter_config.json")
        )
        self.assertEqual(config["r"], 8)
        manifest = json.loads(
            object_storage.get_text("tenants/5/adapters/v2/manifest.json")
        )
        self.assertEqual(manifest["adapter_sha256"], result["adapter_sha256"])
        self.assertEqual(manifest["dataset_key"], dataset_key)
        self.assertEqual(manifest["base_model_name"], "intfloat/multilingual-e5-small")

        # Only dataset + adapter objects exist; nothing was written for the
        # base model itself and no v1 adapter was created.
        root = Path(self.storage_dir)
        keys = sorted(
            str(path.relative_to(root)).replace("\\", "/")
            for path in root.rglob("*")
            if path.is_file()
        )
        self.assertEqual(
            keys,
            [
                "tenants/5/adapters/v2/adapter_config.json",
                "tenants/5/adapters/v2/adapter_model.safetensors",
                "tenants/5/adapters/v2/manifest.json",
                "tenants/5/datasets/v2/train.jsonl",
            ],
        )

    def test_train_requires_dataset_in_object_storage(self):
        with patch.dict(sys.modules, _fake_heavy_modules()):
            with self.assertRaises(object_storage.ObjectStorageError):
                lora_training.train_lora_adapter(
                    tenant_id=5,
                    version=1,
                    dataset_key="tenants/5/datasets/v9",
                )


if __name__ == "__main__":
    unittest.main()
