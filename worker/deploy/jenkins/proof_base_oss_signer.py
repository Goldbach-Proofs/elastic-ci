"""Forced SSH entry point for the Goldbach proof-base publisher."""
import os

import base64
import datetime
import json
import re
import sys
from pathlib import Path

from publish_proof_base import ENDPOINT, HEX_REVISION, HEX_SHA, MAX_ARCHIVE_BYTES, PREFIX, OssStorage, encoded

BUCKET = os.environ["GOLDBACH_OSS_BUCKET"]
REGION = os.environ["GOLDBACH_OSS_REGION"]
PUBLIC_ENDPOINT = os.environ["GOLDBACH_OSS_PUBLIC_ENDPOINT"]
ARCHIVE_KEY = re.compile(re.escape(PREFIX) + r"/(?:runtime|source)/[a-f0-9]{64}\.tar\.zst")
LATEST = PREFIX + "/latest.json"


def execute(request, public, internal):
    action, key = request["action"], request["key"]
    if action == "latest" and key == LATEST:
        return public.get_latest(key)
    if action == "head" and ARCHIVE_KEY.fullmatch(key):
        return public.head_archive(key)
    if action == "sign" and ARCHIVE_KEY.fullmatch(key):
        size, sha256, md5 = request["size"], request["sha256"], request["md5"]
        if (type(size) is not int or not 0 < size < MAX_ARCHIVE_BYTES or not HEX_SHA.fullmatch(sha256)
                or len(base64.b64decode(md5, validate=True)) != 16):
            raise ValueError("Invalid archive description")
        if public.head_archive(key) is not None:
            raise ValueError("Archive key already exists")
        signature = internal.client.presign(internal.sdk.PutObjectRequest(
            bucket=BUCKET, key=key, content_length=size, content_md5=md5, metadata={"sha256": sha256},
        ), expires=datetime.timedelta(minutes=35))
        return {"url": signature.url, "headers": signature.signed_headers or {}}
    if action == "publish" and key == LATEST:
        manifest = request["manifest"]
        if (manifest.get("schema") != 1
                or not all(HEX_REVISION.fullmatch(manifest[name])
                           for name in ("proof_merge_revision", "catalogue_revision"))):
            raise ValueError("Invalid proof base manifest")
        for kind in ("runtime", "source"):
            key = f"{PREFIX}/{kind}/{manifest[kind + '_id']}.tar.zst"
            if not ARCHIVE_KEY.fullmatch(key) or public.head_archive(key) != manifest["objects"][kind]:
                raise ValueError("Manifest references an unverified archive")
        public.put_latest(LATEST, manifest)
        return True
    raise ValueError("OSS request is outside the proof base publisher's permissions")


def main():
    raw = sys.stdin.buffer.read(65_537)
    if len(raw) > 65_536:
        raise SystemExit(64)
    credentials = Path(os.environ["GOLDBACH_OSS_CREDENTIAL_FILE"])
    public = OssStorage(BUCKET, REGION, PUBLIC_ENDPOINT, credentials)
    internal = OssStorage(BUCKET, REGION, ENDPOINT, credentials)
    try:
        data = {"value": execute(json.loads(raw), public, internal)}
    except (ValueError, TypeError, KeyError, public.sdk.exceptions.OperationError) as error:
        detail = error.unwrap() if hasattr(error, "unwrap") else error
        data = {"error": getattr(detail, "code", None) or type(error).__name__}
    sys.stdout.buffer.write(encoded(data))


if __name__ == "__main__":
    main()
