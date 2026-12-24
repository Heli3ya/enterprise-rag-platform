"""DKH-12 subtask 3 — dynamic tenant adapter loading in the AI service."""

import hashlib
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# `adapters` imports the DB pool module; keep the unit tests runnable on a
# workstation that only has the light AI-service test dependencies.
try:  # pragma: no cover - depends on the local environment
    import db  # noqa: F401
except Exception:  # pragma: no cover
    _fake_db = types.ModuleType("db")
    _fake_db.get_db_connection = lambda: None
    _fake_db.release_db_connection = lambda *args, **kwargs: None
    sys.modules["db"] = _fake_db

import adapters
import object_storage


MAIN_SOURCE = (
    Path(__file__).resolve().parent / "main.py"
).read_text(encoding="utf-8")


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value
        self.ttls[key] = ttl

    def incr(self, key):
        value = int(self.store.get(key) or 0) + 1
        self.store[key] = str(value)
        return value


class FakeEmbeddingModel:
    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        return [[0.1, 0.2, 0.3] for _ in texts]


class FakePeft:
    def __init__(self):
        self.disable_calls = 0

    @contextmanager
    def disable_adapter(self):
        self.disable_calls += 1
        yield


class AdapterManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.redis = FakeRedis()
        self._env = patch.dict(
            os.environ,
            {
                "OBJECT_STORAGE_BACKEND": "local",
                "LOCAL_OBJECT_STORAGE_DIR": os.path.join(
                    self._tmp.name, "storage"
                ),
            },
        )
        self._env.start()
        self._redis_patch = patch(
            "adapters.get_redis_client", return_value=self.redis
        )
        self._redis_patch.start()
        self.manager = adapters.AdapterManager()
        self.manager._local_root = Path(self._tmp.name) / "cache"
        self.descriptor = {
            "id": 9,
            "tenant_id": 3,
            "version": 2,
            "name": "tenant-3-lora-v2",
            "base_model_name": "intfloat/multilingual-e5-small",
            "adapter_key": "tenants/3/adapters/v2",
            "adapter_sha256": "",
        }

    def tearDown(self):
        self._redis_patch.stop()
        self._env.stop()
        self._tmp.cleanup()

    def _fake_main(self, embedding_model):
        fake_main = types.ModuleType("main")
        fake_main.inference_lock = threading.Lock()
        fake_main.EMBEDDING_MODEL_NAME = "intfloat/multilingual-e5-small"
        fake_main.models = SimpleNamespace(
            get_embedding_model=lambda: embedding_model
        )
        return fake_main

    # -- pointer resolution ------------------------------------------------
    def test_resolve_descriptor_caches_pointer_and_negative_lookup(self):
        with patch(
            "adapters.fetch_active_model", return_value=self.descriptor
        ) as fetch:
            first = self.manager.resolve_descriptor(3)
            second = self.manager.resolve_descriptor(3)

        self.assertEqual(first["name"], "tenant-3-lora-v2")
        self.assertEqual(second["name"], "tenant-3-lora-v2")
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("embedding:active:3:0", self.redis.store)
        self.assertIn("embedding:active:3:0", self.redis.ttls)

        # After invalidation the generation changes and the DB is re-read.
        result = adapters.invalidate_tenant_adapters(3)
        self.assertTrue(result["invalidated"])
        self.assertEqual(result["version"], 1)
        with patch(
            "adapters.fetch_active_model", return_value=None
        ) as fetch_none:
            self.assertIsNone(self.manager.resolve_descriptor(3))
            self.assertIsNone(self.manager.resolve_descriptor(3))
        self.assertEqual(fetch_none.call_count, 1)
        cached = json.loads(self.redis.store["embedding:active:3:1"])
        self.assertEqual(cached, {"_none": True})

    def test_resolve_descriptor_without_tenant_returns_none(self):
        self.assertIsNone(self.manager.resolve_descriptor(None))
        self.assertIsNone(self.manager.resolve_descriptor(0))
        self.assertIsNone(self.manager.resolve_descriptor("abc"))

    def test_explicit_model_version_skips_active_pointer_cache(self):
        with patch(
            "adapters.fetch_model_version", return_value=self.descriptor
        ) as fetch_version, patch(
            "adapters.fetch_active_model"
        ) as fetch_active:
            descriptor = self.manager.resolve_descriptor(3, model_version_id=9)

        self.assertEqual(descriptor["id"], 9)
        fetch_version.assert_called_once_with(3, 9)
        fetch_active.assert_not_called()
        self.assertEqual(self.redis.store, {})

    # -- adapter download + checksum --------------------------------------
    def _write_adapter_objects(self, weights=b"adapter-weights"):
        object_storage.put_bytes(
            "tenants/3/adapters/v2/adapter_model.safetensors", weights
        )
        object_storage.put_text(
            "tenants/3/adapters/v2/adapter_config.json",
            json.dumps({"r": 8}),
        )
        return hashlib.sha256(weights).hexdigest()

    def test_download_adapter_verifies_checksum(self):
        digest = self._write_adapter_objects()
        descriptor = dict(self.descriptor, adapter_sha256=digest)

        directory = self.manager._download_adapter(descriptor)
        self.assertTrue((directory / "adapter_model.safetensors").is_file())
        self.assertEqual(
            (directory / "adapter_model.safetensors").read_bytes(),
            b"adapter-weights",
        )
        self.assertTrue((directory / "adapter_config.json").is_file())

    def test_download_adapter_rejects_checksum_mismatch(self):
        self._write_adapter_objects()
        descriptor = dict(self.descriptor, adapter_sha256="0" * 64)

        with self.assertRaises(adapters.AdapterLoadError):
            self.manager._download_adapter(descriptor)
        self.assertFalse(
            (
                self.manager._local_root / "tenant_3" / "v2"
            ).exists()
        )

    # -- encode routing and fallback --------------------------------------
    def test_encode_without_adapter_uses_base_model(self):
        embedding_model = FakeEmbeddingModel()
        with patch.dict(sys.modules, {"main": self._fake_main(embedding_model)}), patch.object(
            self.manager,
            "resolve_descriptor",
            return_value=None,
        ):
            vectors, model_name = self.manager.encode(["متن"], tenant_id=3)

        self.assertEqual(vectors, [[0.1, 0.2, 0.3]])
        self.assertEqual(model_name, "intfloat/multilingual-e5-small")
        self.assertEqual(embedding_model.calls[0][0], ["متن"])

    def test_encode_with_adapter_returns_version_name(self):
        embedding_model = FakeEmbeddingModel()
        with patch.dict(sys.modules, {"main": self._fake_main(embedding_model)}), patch.object(
            self.manager,
            "resolve_descriptor",
            return_value=self.descriptor,
        ), patch.object(
            self.manager,
            "_load_adapter_locked",
            return_value="adapter_9",
        ) as load:
            vectors, model_name = self.manager.encode(["متن"], tenant_id=3)

        load.assert_called_once_with(embedding_model, self.descriptor)
        self.assertEqual(len(vectors), 1)
        self.assertEqual(model_name, "tenant-3-lora-v2")

    def test_encode_falls_back_to_base_model_when_adapter_fails(self):
        embedding_model = FakeEmbeddingModel()
        self.manager._wrapped = True
        self.manager._peft = FakePeft()
        with patch.dict(sys.modules, {"main": self._fake_main(embedding_model)}), patch.object(
            self.manager,
            "resolve_descriptor",
            return_value=self.descriptor,
        ), patch.object(
            self.manager,
            "_load_adapter_locked",
            side_effect=adapters.AdapterLoadError("broken adapter"),
        ):
            vectors, model_name = self.manager.encode(["متن"], tenant_id=3)

        self.assertEqual(len(vectors), 1)
        self.assertEqual(model_name, "intfloat/multilingual-e5-small")
        self.assertEqual(self.manager._peft.disable_calls, 1)
        self.assertEqual(embedding_model.calls[0][0], ["متن"])

    def test_encode_query_returns_tuple_and_model_name(self):
        embedding_model = FakeEmbeddingModel()
        with patch.dict(sys.modules, {"main": self._fake_main(embedding_model)}), patch.object(
            self.manager,
            "resolve_descriptor",
            return_value=None,
        ):
            vector, model_name = self.manager.encode_query("پرسش", tenant_id=3)

        self.assertEqual(vector, (0.1, 0.2, 0.3))
        self.assertEqual(model_name, "intfloat/multilingual-e5-small")
        self.assertIsInstance(vector, tuple)

    def test_invalidate_without_redis_reports_not_invalidated(self):
        with patch("adapters.get_redis_client", return_value=None):
            result = adapters.invalidate_tenant_adapters(3)
        self.assertEqual(
            result,
            {"invalidated": False, "tenant_id": 3, "version": 0},
        )


class EmbedEndpointContractTests(unittest.TestCase):
    """The FastAPI layer must forward tenant scope and return the model name."""

    def test_embed_request_accepts_tenant_scope(self):
        self.assertIn("tenant_id: int | None", MAIN_SOURCE)
        self.assertIn("model_version_id: int | None", MAIN_SOURCE)
        self.assertIn("adapter_manager.encode(", MAIN_SOURCE)
        self.assertIn('"model_name": model_name', MAIN_SOURCE)

    def test_training_and_invalidation_endpoints_exist(self):
        self.assertIn('@app.post("/api/embedding/train/")', MAIN_SOURCE)
        self.assertIn('@app.post("/api/embedding/invalidate/")', MAIN_SOURCE)
        self.assertIn("training_lock", MAIN_SOURCE)
        self.assertIn("train_lora_adapter(", MAIN_SOURCE)

    def test_vector_search_uses_active_model_name_filter(self):
        self.assertIn("adapter_manager.encode_query(", MAIN_SOURCE)
        self.assertIn("e.model_name = %s", MAIN_SOURCE)
        self.assertIn("active_model_name", MAIN_SOURCE)


if __name__ == "__main__":
    unittest.main()
