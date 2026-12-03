"""Forced SSH broker for the authoritative Goldbach cache prefix."""
import os

import base64
import datetime
import json
import sys
from pathlib import Path

from goldbach_cache_pool import BUCKET, ENDPOINT, PLAN_LIMIT_OBJECTS, PREFIX, validate_record
from publish_proof_base import OssStorage

PUBLIC_ENDPOINT = os.environ["GOLDBACH_OSS_PUBLIC_ENDPOINT"]
MAX_REQUEST_BYTES = 32_768


def execute(request, public, internal):
    action = request["action"]
    if action == "cache-get-batch":
        batch = request["records"]
        if request["key"] != PREFIX or not 0 < len(batch) <= PLAN_LIMIT_OBJECTS:
            raise ValueError("Invalid Goldbach cache batch")
        return [get_grant(record, record["version"], internal) for record in batch]
    record = request["record"]
    validate_record(record)
    key = record["key"]
    if key != request["key"]:
        raise ValueError("Invalid Goldbach cache object key")
    if action == "cache-get":
        return get_grant(record, request["version"], internal)
    if action not in {"cache-head", "cache-put"}:
        raise ValueError("Unknown Goldbach cache signing operation")
    previous = public.read_object(public.client.head_object, public.sdk.HeadObjectRequest(bucket=BUCKET, key=key))
    if (previous and previous.content_length == record["size"] and previous.version_id
            and (previous.metadata or {}).get("sha256") == record["sha256"]):
        return {"version": previous.version_id}
    if action == "cache-head":
        return {}
    md5 = request["md5"]
    if len(base64.b64decode(md5, validate=True)) != 16:
        raise ValueError("Invalid Goldbach cache write digest")
    signed = internal.client.presign(internal.sdk.PutObjectRequest(
        bucket=BUCKET, key=key, content_length=record["size"], content_md5=md5,
        metadata={"sha256": record["sha256"]},
    ), expires=datetime.timedelta(minutes=10))
    return {"url": signed.url, "headers": signed.signed_headers or {}}


def get_grant(record, version, internal):
    validate_record(record)
    if not isinstance(version, str) or not 1 <= len(version) <= 128:
        raise ValueError("An OSS object version is required for Goldbach cache reads")
    signed = internal.client.presign(internal.sdk.GetObjectRequest(
        bucket=BUCKET, key=record["key"], version_id=version,
    ), expires=datetime.timedelta(minutes=10))
    return {"url": signed.url, "headers": signed.signed_headers or {}}


def main():
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
        raise SystemExit(64)
    credentials = Path(os.environ["GOLDBACH_OSS_CREDENTIAL_FILE"])
    public = OssStorage(BUCKET, os.environ["GOLDBACH_OSS_REGION"], PUBLIC_ENDPOINT, credentials)
    internal = OssStorage(BUCKET, os.environ["GOLDBACH_OSS_REGION"], ENDPOINT, credentials)
    try:
        reply = {"value": execute(json.loads(raw), public, internal)}
    except (ValueError, TypeError, KeyError, public.sdk.exceptions.OperationError) as error:
        detail = error.unwrap() if hasattr(error, "unwrap") else error
        reply = {"error": getattr(detail, "code", None) or type(error).__name__}
    sys.stdout.write(json.dumps(reply))


if __name__ == "__main__":
    main()
