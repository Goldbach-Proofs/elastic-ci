"""Forced SSH broker for the authoritative Goldbach cache prefix."""
import os

import base64
import datetime
import json
import sys
from pathlib import Path

from goldbach_cache_pool import (
    BUCKET,
    ENDPOINT,
    PLAN_LIMIT_OBJECTS,
    PREFIX,
    validate_record,
    validate_staging_record,
)
from publish_proof_base import OssStorage

PUBLIC_ENDPOINT = os.environ["GOLDBACH_OSS_PUBLIC_ENDPOINT"]
MAX_REQUEST_BYTES = 32_768


WORKER_ACTIONS = frozenset({"worker-cache-head", "worker-cache-put"})


def execute(request, public, internal):
    action = request["action"]
    role = os.environ.get("GOLDBACH_SIGNER_ROLE", "controller")
    if role == "worker" and action not in WORKER_ACTIONS:
        raise ValueError("Worker signer role may only write to the staging prefix")
    if action == "cache-get-batch":
        batch = request["records"]
        if request["key"] != PREFIX or not 0 < len(batch) <= PLAN_LIMIT_OBJECTS:
            raise ValueError("Invalid Goldbach cache batch")
        return [get_grant(record, record["version"], internal) for record in batch]
    if action in WORKER_ACTIONS:
        record = request["record"]
        expected_worker = os.environ.get("GOLDBACH_SIGNER_WORKER") or None
        validate_staging_record(record, worker=expected_worker)
        key = record["key"]
        if key != request["key"]:
            raise ValueError("Invalid Goldbach staging cache object key")
        previous = public.read_object(public.client.head_object, public.sdk.HeadObjectRequest(bucket=BUCKET, key=key))
        if (previous and previous.content_length == record["size"] and previous.version_id
                and (previous.metadata or {}).get("sha256") == record["sha256"]
                and (previous.metadata or {}).get("worker") == record["worker"]):
            return {"version": previous.version_id}
        if action == "worker-cache-head":
            return {}
        md5 = request["md5"]
        if len(base64.b64decode(md5, validate=True)) != 16:
            raise ValueError("Invalid Goldbach staging write digest")
        signed = internal.client.presign(internal.sdk.PutObjectRequest(
            bucket=BUCKET, key=key, content_length=record["size"], content_md5=md5,
            metadata={"sha256": record["sha256"], "worker": record["worker"]},
        ), expires=datetime.timedelta(minutes=10))
        return {"url": signed.url, "headers": signed.signed_headers or {}}
    if action == "cache-promote":
        source_record = request["source_record"]
        record = request["record"]
        validate_staging_record(source_record)
        validate_record(record)
        if (record["key"] != request["key"]
                or source_record["name"] != record["name"]
                or source_record["size"] != record["size"]
                or source_record["sha256"] != record["sha256"]):
            raise ValueError("Goldbach cache promotion descriptor mismatch")
        existing = public.read_object(public.client.head_object,
                                      public.sdk.HeadObjectRequest(bucket=BUCKET, key=record["key"]))
        if (existing and existing.content_length == record["size"] and existing.version_id
                and (existing.metadata or {}).get("sha256") == record["sha256"]):
            return {"version": existing.version_id, "promoted": False}
        head_kwargs = {"bucket": BUCKET, "key": source_record["key"]}
        if source_record.get("version"):
            head_kwargs["version_id"] = source_record["version"]
        staged = public.read_object(public.client.head_object, public.sdk.HeadObjectRequest(**head_kwargs))
        if (not staged or staged.content_length != source_record["size"]
                or (staged.metadata or {}).get("sha256") != source_record["sha256"]
                or (staged.metadata or {}).get("worker") != source_record["worker"]
                or (source_record.get("version") and staged.version_id != source_record["version"])):
            raise ValueError("Staged Goldbach cache object is missing or mismatched")
        copy_request = public.sdk.CopyObjectRequest(
            bucket=BUCKET,
            key=record["key"],
            source_bucket=BUCKET,
            source_key=source_record["key"],
            source_version_id=staged.version_id,
            metadata_directive="REPLACE",
            metadata={"sha256": record["sha256"]},
        )
        public.client.copy_object(copy_request)
        promoted = public.read_object(public.client.head_object,
                                      public.sdk.HeadObjectRequest(bucket=BUCKET, key=record["key"]))
        if (not promoted or promoted.content_length != record["size"] or not promoted.version_id
                or (promoted.metadata or {}).get("sha256") != record["sha256"]):
            raise ValueError("Promoted Goldbach cache object could not be confirmed")
        return {"version": promoted.version_id, "promoted": True}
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
