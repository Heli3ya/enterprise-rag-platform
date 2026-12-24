"""Versioned object storage for tenant embedding datasets and LoRA adapters.

The default backend is the local filesystem so unit tests and single-host
development need no extra service. In Docker Compose the backend is S3
against MinIO, addressed with the same key layout:

    tenants/<tenant_id>/datasets/v<version>/train.jsonl
    tenants/<tenant_id>/datasets/v<version>/val.jsonl
    tenants/<tenant_id>/datasets/v<version>/manifest.json
    tenants/<tenant_id>/adapters/v<version>/adapter_config.json
    tenants/<tenant_id>/adapters/v<version>/adapter_model.safetensors
    tenants/<tenant_id>/adapters/v<version>/manifest.json

Every object is immutable: a new training run always writes a new version
prefix instead of overwriting an existing adapter.
"""

from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path


class ObjectStorageError(RuntimeError):
    """The object storage backend is unavailable or rejected the request."""


_client = None
_client_lock = threading.Lock()
_bucket_ready = set()


def backend_name() -> str:
    return (os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local").strip().lower()


def bucket_name() -> str:
    return (os.getenv("OBJECT_STORAGE_BUCKET", "rag-models") or "rag-models").strip()


def local_root() -> Path:
    raw = os.getenv(
        "LOCAL_OBJECT_STORAGE_DIR",
        os.path.join(tempfile.gettempdir(), "enterprise-rag-object-storage"),
    )
    return Path(raw)


def _safe_local_path(key: str) -> Path:
    normalized = (key or "").strip().lstrip("/")
    if not normalized or ".." in normalized.split("/"):
        raise ObjectStorageError("Invalid object storage key.")
    root = local_root()
    root.mkdir(parents=True, exist_ok=True)
    return root / normalized


def _get_s3_client():
    global _client
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise ObjectStorageError(
                "boto3 is required for the S3 object storage backend."
            ) from exc

        endpoint = os.getenv("OBJECT_STORAGE_ENDPOINT", "").strip() or None
        access_key = os.getenv("OBJECT_STORAGE_ACCESS_KEY", "").strip() or None
        secret_key = os.getenv("OBJECT_STORAGE_SECRET_KEY", "").strip() or None
        region = os.getenv("OBJECT_STORAGE_REGION", "us-east-1").strip()

        _client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 2},
            ),
        )
        return _client


def _ensure_bucket(client):
    name = bucket_name()
    if name in _bucket_ready:
        return
    with _client_lock:
        if name in _bucket_ready:
            return
        try:
            client.head_bucket(Bucket=name)
        except Exception:
            try:
                region = os.getenv("OBJECT_STORAGE_REGION", "us-east-1").strip()
                kwargs = {"Bucket": name}
                if region and region != "us-east-1":
                    kwargs["CreateBucketConfiguration"] = {
                        "LocationConstraint": region
                    }
                client.create_bucket(**kwargs)
            except Exception as exc:
                raise ObjectStorageError(
                    f"Could not create object storage bucket '{name}': {exc}"
                ) from exc
        _bucket_ready.add(name)


def put_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    if backend_name() == "s3":
        client = _get_s3_client()
        _ensure_bucket(client)
        try:
            client.put_object(
                Bucket=bucket_name(),
                Key=key,
                Body=data,
                ContentType=content_type,
            )
        except Exception as exc:
            raise ObjectStorageError(
                f"Could not store object '{key}': {exc}"
            ) from exc
        return key

    path = _safe_local_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return key


def get_bytes(key: str) -> bytes:
    if backend_name() == "s3":
        client = _get_s3_client()
        _ensure_bucket(client)
        try:
            response = client.get_object(Bucket=bucket_name(), Key=key)
            return response["Body"].read()
        except Exception as exc:
            raise ObjectStorageError(
                f"Could not read object '{key}': {exc}"
            ) from exc

    path = _safe_local_path(key)
    if not path.is_file():
        raise ObjectStorageError(f"Object '{key}' was not found.")
    return path.read_bytes()


def exists(key: str) -> bool:
    if backend_name() == "s3":
        try:
            client = _get_s3_client()
            _ensure_bucket(client)
            client.head_object(Bucket=bucket_name(), Key=key)
            return True
        except Exception:
            return False

    try:
        return _safe_local_path(key).is_file()
    except ObjectStorageError:
        return False


def put_text(key: str, text: str, content_type: str = "text/plain; charset=utf-8") -> str:
    return put_bytes(key, text.encode("utf-8"), content_type=content_type)


def get_text(key: str) -> str:
    return get_bytes(key).decode("utf-8")
