"""Subtask 3 (DKH-12): dynamic tenant adapter loading in the AI service.

`POST /api/embed/` and `POST /api/vector-search/` call this manager with a
`tenant_id`. The manager looks up the tenant's active adapter pointer
(Redis-cached, backed by `documents_tenantembeddingmodel`), downloads the
versioned adapter files from object storage if needed, verifies their
checksum, and switches the shared PEFT-wrapped base model to that adapter
inside the existing inference lock.

If the tenant has no active adapter — or loading fails for any reason —
the call transparently falls back to the untouched base model. The base
model is never modified on disk and all adapter files live under
versioned object-storage prefixes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
from collections import OrderedDict
from pathlib import Path

from db import get_db_connection, release_db_connection
from object_storage import get_bytes
from lora_training import DEFAULT_BASE_MODEL, detect_target_modules


POINTER_TTL = int(os.getenv("AI_ADAPTER_POINTER_TTL", "30"))
CACHE_SIZE = int(os.getenv("AI_ADAPTER_CACHE_SIZE", "4"))
CACHE_DIR = os.getenv("AI_ADAPTER_CACHE_DIR", "/tmp/rag-adapters")
REDIS_CACHE_URL = os.getenv("REDIS_CACHE_URL", "redis://127.0.0.1:6379/1")


class AdapterLoadError(RuntimeError):
    pass


_redis_client = None
_redis_checked = False
_redis_lock = threading.Lock()


def get_redis_client():
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    with _redis_lock:
        if _redis_checked:
            return _redis_client
        _redis_checked = True
        try:
            import redis

            client = redis.Redis.from_url(
                REDIS_CACHE_URL,
                socket_connect_timeout=1,
                socket_timeout=2,
                decode_responses=True,
            )
            client.ping()
            _redis_client = client
        except Exception:
            _redis_client = None
    return _redis_client


def _cache_get(key):
    client = get_redis_client()
    if client is None:
        return None
    try:
        raw = client.get(key)
        return json.loads(raw) if raw is not None else None
    except Exception:
        return None


def _cache_set(key, value, ttl=POINTER_TTL):
    client = get_redis_client()
    if client is None:
        return
    try:
        client.setex(key, max(1, int(ttl)), json.dumps(value, ensure_ascii=False))
    except Exception:
        pass


def cache_generation(tenant_id: int) -> int:
    client = get_redis_client()
    if client is None:
        return 0
    try:
        raw = client.get(f"embedding:version:{int(tenant_id)}")
        return int(raw) if raw is not None else 0
    except Exception:
        return 0


def invalidate_tenant_adapters(tenant_id: int) -> dict:
    """Bump the tenant's pointer generation after an atomic switch/rollback."""

    client = get_redis_client()
    if client is None:
        return {"invalidated": False, "tenant_id": int(tenant_id), "version": 0}
    try:
        version = int(client.incr(f"embedding:version:{int(tenant_id)}"))
        return {"invalidated": True, "tenant_id": int(tenant_id), "version": version}
    except Exception:
        return {"invalidated": False, "tenant_id": int(tenant_id), "version": 0}


def _query_model(sql: str, params):
    connection = None
    discard = False
    try:
        connection = get_db_connection()
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
        if not row:
            return None
        return {
            "id": int(row[0]),
            "tenant_id": int(row[1]),
            "version": int(row[2]),
            "name": row[3],
            "base_model_name": row[4],
            "adapter_key": row[5] or "",
            "adapter_sha256": row[6] or "",
        }
    except Exception as exc:
        print(f"[ai_service] adapter pointer lookup failed: {exc}", flush=True)
        discard = connection is not None
        return None
    finally:
        if connection is not None:
            release_db_connection(connection, discard=discard)


def fetch_active_model(tenant_id: int):
    return _query_model(
        """
        SELECT id, tenant_id, version, name, base_model_name,
               adapter_key, adapter_sha256
        FROM documents_tenantembeddingmodel
        WHERE tenant_id = %s
          AND is_active = TRUE
          AND status = 'active'
          AND adapter_key <> ''
        LIMIT 1
        """,
        (int(tenant_id),),
    )


def fetch_model_version(tenant_id: int, model_version_id: int):
    return _query_model(
        """
        SELECT id, tenant_id, version, name, base_model_name,
               adapter_key, adapter_sha256
        FROM documents_tenantembeddingmodel
        WHERE id = %s
          AND tenant_id = %s
          AND status IN ('ready', 'reindexing', 'active')
          AND adapter_key <> ''
        LIMIT 1
        """,
        (int(model_version_id), int(tenant_id)),
    )


class AdapterManager:
    """Owns the PEFT wrapper around the shared serving embedding model."""

    def __init__(self):
        self._peft = None
        self._wrapped = False
        self._loaded = OrderedDict()
        self._active_name = None
        self._local_root = Path(CACHE_DIR)

    # -- pointer resolution ------------------------------------------------
    def resolve_descriptor(self, tenant_id, model_version_id=None):
        if not tenant_id:
            return None
        try:
            tenant_id = int(tenant_id)
        except (TypeError, ValueError):
            return None

        if model_version_id:
            try:
                return fetch_model_version(tenant_id, int(model_version_id))
            except Exception:
                return None

        generation = cache_generation(tenant_id)
        cache_key = f"embedding:active:{tenant_id}:{generation}"
        cached = _cache_get(cache_key)
        if isinstance(cached, dict):
            if cached.get("_none"):
                return None
            return cached

        descriptor = fetch_active_model(tenant_id)
        if descriptor is None:
            _cache_set(cache_key, {"_none": True})
            return None

        _cache_set(cache_key, descriptor)
        return descriptor

    # -- PEFT wrapping and adapter loading ---------------------------------
    def _ensure_wrapped_locked(self, st):
        if self._wrapped:
            return self._peft

        from peft import LoraConfig, PeftModel

        auto_model = st[0].auto_model
        targets = detect_target_modules(auto_model)
        config = LoraConfig(
            r=int(os.getenv("AI_LORA_R", "8")),
            lora_alpha=int(os.getenv("AI_LORA_ALPHA", "16")),
            lora_dropout=float(os.getenv("AI_LORA_DROPOUT", "0.05")),
            target_modules=targets,
            task_type="FEATURE_EXTRACTION",
            bias="none",
        )
        peft_model = PeftModel(auto_model, config, adapter_name="__base__")
        peft_model.eval()
        st[0].auto_model = peft_model
        self._peft = peft_model
        self._wrapped = True
        return peft_model

    def _local_adapter_dir(self, descriptor) -> Path:
        return (
            self._local_root
            / f"tenant_{descriptor['tenant_id']}"
            / f"v{descriptor['version']}"
        )

    def _download_adapter(self, descriptor) -> Path:
        prefix = (descriptor.get("adapter_key") or "").rstrip("/")
        if not prefix:
            raise AdapterLoadError("Adapter key is empty.")

        target = self._local_adapter_dir(descriptor)
        config_path = target / "adapter_config.json"
        weights_path = target / "adapter_model.safetensors"

        weights = get_bytes(f"{prefix}/adapter_model.safetensors")
        expected = (descriptor.get("adapter_sha256") or "").strip().lower()
        if expected:
            actual = hashlib.sha256(weights).hexdigest()
            if actual != expected:
                raise AdapterLoadError(
                    "Adapter checksum mismatch; refusing to load."
                )

        config_bytes = get_bytes(f"{prefix}/adapter_config.json")
        target.mkdir(parents=True, exist_ok=True)
        config_path.write_bytes(config_bytes)
        weights_path.write_bytes(weights)
        return target

    def _load_adapter_locked(self, st, descriptor) -> str:
        peft_model = self._ensure_wrapped_locked(st)
        name = f"adapter_{int(descriptor['id'])}"

        if name in self._loaded:
            self._loaded.move_to_end(name)
            peft_model.set_adapter(name)
            self._active_name = name
            return name

        directory = self._download_adapter(descriptor)
        try:
            peft_model.load_adapter(str(directory), adapter_name=name)
            peft_model.eval()
        except Exception as exc:
            raise AdapterLoadError(f"Could not load adapter: {exc}") from exc

        self._loaded[name] = str(directory)
        while len(self._loaded) > max(1, CACHE_SIZE):
            oldest_name, oldest_dir = next(iter(self._loaded.items()))
            if oldest_name == name or oldest_name == self._active_name:
                break
            self._loaded.pop(oldest_name, None)
            try:
                peft_model.delete_adapter(oldest_name)
            except Exception:
                pass
            shutil.rmtree(oldest_dir, ignore_errors=True)

        peft_model.set_adapter(name)
        self._active_name = name
        return name

    # -- public encode API --------------------------------------------------
    def encode(
        self,
        texts,
        *,
        tenant_id=None,
        model_version_id=None,
        **encode_kwargs,
    ):
        """Encode texts with the tenant adapter, falling back to the base model.

        Returns `(vectors, model_name)`. `model_name` is the adapter version
        name (stored on the `Embedding` row) or the base model name when no
        adapter is active or loading fails.
        """

        # Imported lazily: `main` imports this module while defining routes.
        import main

        descriptor = self.resolve_descriptor(tenant_id, model_version_id)

        with main.inference_lock:
            st = main.models.get_embedding_model()
            model_name = main.EMBEDDING_MODEL_NAME
            adapter_name = None

            if descriptor is not None:
                try:
                    adapter_name = self._load_adapter_locked(st, descriptor)
                    model_name = descriptor["name"]
                except Exception as exc:
                    print(
                        f"[ai_service] adapter load failed for tenant "
                        f"{descriptor.get('tenant_id')}: {exc}; using base model",
                        flush=True,
                    )
                    adapter_name = None
                    model_name = main.EMBEDDING_MODEL_NAME

            if adapter_name is not None:
                vectors = st.encode(texts, **encode_kwargs)
            elif self._wrapped and self._peft is not None:
                with self._peft.disable_adapter():
                    vectors = st.encode(texts, **encode_kwargs)
            else:
                vectors = st.encode(texts, **encode_kwargs)

        return vectors, model_name

    def encode_query(self, query: str, *, tenant_id=None, model_version_id=None):
        vectors, model_name = self.encode(
            [query],
            tenant_id=tenant_id,
            model_version_id=model_version_id,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        vector = vectors[0]
        return tuple(float(value) for value in vector), model_name


manager = AdapterManager()
