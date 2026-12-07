"""Cryptographic digests, cache keys, HMAC callbacks, and signed local URLs."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from pathlib import Path
from urllib.parse import quote, urlencode

CACHE_KEY_VERSION = "goldbach-ci-v2-cache-v1"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_b64_file(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode("ascii")


def sha256_and_md5_b64_file(path: Path) -> tuple[str, str]:
    """Compute SHA-256 hex and base64 MD5 in a single 1 MiB streaming pass."""
    h_sha = hashlib.sha256()
    h_md5 = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h_sha.update(chunk)
            h_md5.update(chunk)
    return h_sha.hexdigest(), base64.b64encode(h_md5.digest()).decode("ascii")


def compute_cache_key(
    *,
    base_snapshot_id: str,
    lean_version_id: str,
    module: str,
    source_sha256: str,
    direct_import_keys: list[str],
) -> str:
    """Content-addressed cache key for an accepted .olean / .leck artifact."""
    h = hashlib.sha256()
    h.update(CACHE_KEY_VERSION.encode("ascii") + b"\0")
    h.update(base_snapshot_id.encode("ascii") + b"\0")
    h.update(lean_version_id.encode("ascii") + b"\0")
    h.update(module.encode("ascii") + b"\0")
    h.update(source_sha256.encode("ascii") + b"\0")
    for dep_key in sorted(direct_import_keys):
        h.update(dep_key.encode("ascii") + b"\0")
    return h.hexdigest()


def sign_webhook_body(secret: str, timestamp: int, raw_body: bytes) -> str:
    msg = f"{timestamp}.".encode("ascii") + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_body(
    secret: str,
    timestamp_header: str,
    signature_header: str,
    raw_body: bytes,
    *,
    max_skew_seconds: int = 300,
) -> bool:
    try:
        ts = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - ts) > max_skew_seconds:
        return False
    expected = sign_webhook_body(secret, ts, raw_body)
    return hmac.compare_digest(expected, signature_header or "")


def sign_local_storage_url(
    base_url: str,
    secret: str,
    *,
    method: str,
    storage_key: str,
    expires_at_ts: int,
    size_bytes: int | None = None,
) -> str:
    clean_key = storage_key.lstrip("/")
    canonical = f"{method.upper()}\n{clean_key}\n{expires_at_ts}\n{size_bytes if size_bytes is not None else ''}"
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    params: dict[str, str | int] = {"exp": expires_at_ts, "sig": sig}
    if size_bytes is not None:
        params["size"] = size_bytes
    quoted = quote(clean_key, safe="/")
    return f"{base_url.rstrip('/')}/api/storage/v1/obj/{quoted}?{urlencode(params)}"


def verify_local_storage_sig(
    secret: str,
    *,
    method: str,
    storage_key: str,
    exp: int,
    sig: str,
    size_bytes: int | None = None,
) -> bool:
    if exp < int(time.time()):
        return False
    clean_key = storage_key.lstrip("/")
    canonical = f"{method.upper()}\n{clean_key}\n{exp}\n{size_bytes if size_bytes is not None else ''}"
    expected = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig or "")
