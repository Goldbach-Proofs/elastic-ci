"""Publish an active Goldbach proof base to private Hangzhou OSS."""

import argparse
import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from lean_dep_cache import proof_base_revision

SCHEMA = 1
TOOLCHAIN_LOCKS = ("lean-toolchain", "lakefile.toml", "lake-manifest.json")
ENDPOINT = os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"]
PREFIX = "maintenance/goldbach-main/proof-bases/published/v1"
MAX_ARCHIVE_BYTES = 4_900_000_000
HEX_SHA = re.compile(r"[0-9a-f]{64}")
HEX_REVISION = re.compile(r"[0-9a-f]{40}")


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Snapshot:
    path: Path
    revision: str
    catalogue: str
    markers: tuple
    hashes: dict

    @classmethod
    def current(cls, store):
        path = (store / "current").resolve(strict=True)
        if path.parent != store.resolve():
            raise ValueError("Proof base is outside the configured snapshot store")
        revision_file = proof_base_revision(path)
        catalogue_file = path / "CATALOGUE_REVISION"
        revision = revision_file.read_text().strip()
        catalogue = catalogue_file.read_text().strip()
        if not all(HEX_REVISION.fullmatch(value) for value in (revision, catalogue)):
            raise ValueError("Invalid Goldbach proof or catalogue revision")
        markers = (revision_file.name, catalogue_file.name, ".kernel-replay-base", "verified-imports.json")
        files = (*markers, "lean/.lake/build/bin/checklemma", *(f"lean/{name}" for name in TOOLCHAIN_LOCKS))
        return cls(path, revision, catalogue, markers, {name: digest(path / name) for name in files})

    def source_id(self):
        return hashlib.sha256(encoded({"revision": self.revision, "catalogue": self.catalogue,
                                       "files": self.hashes})).hexdigest()

    def runtime_id(self):
        root = self.path / "lean/.lake"
        fingerprint = hashlib.sha256(encoded({name: value for name, value in self.hashes.items()
                                              if name.startswith("lean/")}))
        # Published proof snapshots hardlink their existing runtime files. The
        # inode and timestamps identify a replacement without rereading every object.
        for directory, children, files in os.walk(root):
            path = Path(directory)
            children[:] = sorted(name for name in children if name != ".git"
                                 and not (path.name == "build" and name == "ir")
                                 and not (path.name == ".lake" and name == "config"))
            for name in sorted((*files, *(name for name in children if (path / name).is_symlink()))):
                if name == ".git":
                    continue
                artifact = path / name
                stat = artifact.lstat()
                info = [str(artifact.relative_to(root)), stat.st_dev, stat.st_ino,
                        stat.st_size, stat.st_mtime_ns, stat.st_mode]
                if artifact.is_symlink():
                    info.append(os.readlink(artifact))
                fingerprint.update(encoded(info))
        return fingerprint.hexdigest()


def make_archive(snapshot, destination, runtime):
    options = ["--exclude-vcs", "--sort=name", "--use-compress-program=zstd -T1 -3"]
    if runtime:
        options += ["--exclude=*/.lake/build/ir", "--exclude=*/.lake/config"]
        paths = ["lean/.lake"]
    else:
        options += ["--exclude=lean/.lake", "--exclude=*/.github"]
        paths = [*snapshot.markers, "lean"]
    subprocess.run(["nice", "-n", "15", "ionice", "-c3", "tar", *options, "-C", str(snapshot.path),
                    "-cf", str(destination), *paths], check=True, timeout=1800)


def publish(store, work, prefix, storage):
    """Set latest only after both versioned objects have been checked."""
    with (work / "publish.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        latest_key = f"{prefix}/latest.json"
        latest = storage.get_latest(latest_key)
        snapshot = Snapshot.current(store)
        source_id = snapshot.source_id()
        runtime_fingerprint = snapshot.runtime_id()
        if (latest and latest.get("source_id") == source_id
                and latest.get("runtime_fingerprint", latest.get("runtime_id")) == runtime_fingerprint):
            return "unchanged"
        runtime_id = runtime_fingerprint
        objects = {}
        for kind, identity in (("runtime", runtime_id), ("source", source_id)):
            key = f"{prefix}/{kind}/{identity}.tar.zst"
            objects[kind] = storage.head_archive(key)
            if objects[kind] is None:
                with tempfile.TemporaryDirectory(prefix="snapshot-", dir=work) as temporary:
                    path = Path(temporary) / "base.tar.zst"
                    make_archive(snapshot, path, kind == "runtime")
                    old = latest["objects"]["runtime"] if latest and kind == "runtime" else None
                    if (old and path.stat().st_size == old["size"] and digest(path) == old["sha256"]
                            and storage.head_archive(old["key"]) == old):
                        objects[kind] = old
                        runtime_id = latest["runtime_id"]
                    else:
                        objects[kind] = storage.put_archive(key, path)
        current = Snapshot.current(store)
        if current.source_id() != source_id or current.runtime_id() != runtime_fingerprint:
            return "superseded"
        storage.put_latest(latest_key, {
            "schema": SCHEMA, "proof_merge_revision": snapshot.revision, "catalogue_revision": snapshot.catalogue,
            "source_id": source_id, "runtime_id": runtime_id, "runtime_fingerprint": runtime_fingerprint,
            "files_sha256": snapshot.hashes, "objects": objects,
        })
        return "published"


class OssStorage:
    def __init__(self, bucket, region, endpoint, credentials):
        import alibabacloud_oss_v2 as sdk
        secret = json.loads(credentials.read_text())
        config = sdk.config.load_default()
        config.region = region
        config.endpoint = endpoint
        config.credentials_provider = sdk.credentials.StaticCredentialsProvider(
            secret["access_key_id"], secret["access_key_secret"], secret.get("security_token"))
        self.sdk, self.client, self.bucket = sdk, sdk.Client(config), bucket

    def read_object(self, operation, request):
        try:
            return operation(request)
        except self.sdk.exceptions.OperationError as error:
            cause = error.unwrap()
            if isinstance(cause, self.sdk.exceptions.ServiceError) and cause.status_code == 404:
                return None
            raise

    def get_latest(self, key):
        result = self.read_object(self.client.get_object, self.sdk.GetObjectRequest(bucket=self.bucket, key=key))
        if result is None:
            return None
        with result.body as body:
            if result.content_length is None or result.content_length > 65_536:
                raise ValueError("Oversized latest proof base manifest")
            data = body.read()
        if len(data) > 65_536:
            raise ValueError("Oversized latest proof base manifest")
        return json.loads(data)

    def head_archive(self, key):
        result = self.read_object(self.client.head_object, self.sdk.HeadObjectRequest(bucket=self.bucket, key=key))
        if result is None:
            return None
        checksum = (result.metadata or {}).get("sha256", "")
        if not HEX_SHA.fullmatch(checksum) or not result.version_id or not 0 < result.content_length < MAX_ARCHIVE_BYTES:
            raise ValueError(f"Unverified proof base object {key}")
        return {"key": key, "version_id": result.version_id, "sha256": checksum, "size": result.content_length}

    def put_archive(self, key, path):
        size, sha256, md5 = archive_checksums(path)
        with path.open("rb") as stream:
            self.client.put_object(self.sdk.PutObjectRequest(
                bucket=self.bucket, key=key, body=stream, content_length=size,
                content_md5=md5, metadata={"sha256": sha256},
            ))
        version = self.head_archive(key)
        if version is None or version["size"] != size or version["sha256"] != sha256:
            raise ValueError(f"Uploaded proof base checksum differs for {key}")
        return version

    def put_latest(self, key, manifest):
        data = encoded(manifest)
        self.client.put_object(self.sdk.PutObjectRequest(
            bucket=self.bucket, key=key, body=data, content_length=len(data), content_type="application/json",
            cache_control="no-cache",
            content_md5=base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
        ))
        if self.get_latest(key) != manifest:
            raise ValueError("Latest proof base manifest differs after publication")


def archive_checksums(path):
    size = path.stat().st_size
    if not 0 < size < MAX_ARCHIVE_BYTES:
        raise ValueError("Proof base archive exceeds the single-upload limit")
    sha256 = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            sha256.update(chunk)
            md5.update(chunk)
    return size, sha256.hexdigest(), base64.b64encode(md5.digest()).decode()


class SignedOssStorage:
    """Use a forced SSH command to authorize only this publisher's objects."""

    def __init__(self, destination, identity, known_hosts, bucket, endpoint):
        self.host = bucket + "." + urlsplit(endpoint).hostname
        self.command = [
            "/usr/bin/ssh", "-T", "-F", "/dev/null", "-i", str(identity),
            "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
            "-o", f"UserKnownHostsFile={known_hosts}", destination,
        ]

    def request(self, action, key, **parameters):
        result = subprocess.run(self.command, input=encoded({"action": action, "key": key, **parameters}),
                                stdout=subprocess.PIPE, check=True, timeout=40)
        if len(result.stdout) > 65_536:
            raise ValueError("Oversized response from the OSS signing service")
        response = json.loads(result.stdout)
        if "error" in response:
            raise RuntimeError(f"OSS signing operation {action} failed with {response['error']}")
        return response["value"]

    def get_latest(self, key):
        return self.request("latest", key)

    def head_archive(self, key):
        return self.request("head", key)

    def put_archive(self, key, path):
        size, sha256, md5 = archive_checksums(path)
        signature = self.request("sign", key, size=size, sha256=sha256, md5=md5)
        url = urlsplit(signature["url"])
        if url.scheme != "https" or url.hostname != self.host or url.path != "/" + key:
            raise ValueError("Invalid OSS upload destination")
        config = "url = " + json.dumps(signature["url"]) + "\n"
        for name, value in signature["headers"].items():
            if not re.fullmatch(r"[A-Za-z0-9-]+", name) or "\r" in value or "\n" in value:
                raise ValueError("Invalid signed OSS request header")
            config += "header = " + json.dumps(f"{name}: {value}") + "\n"
        # Pass the temporary URL on stdin so it is absent from the process arguments.
        subprocess.run(["curl", "--config", "-", "--proto", "=https", "--silent", "--fail",
                        "--retry", "2", "--connect-timeout", "12", "--max-time", "1800",
                        "--output", "/dev/null", "--upload-file", str(path)],
                       input=config, text=True, check=True, timeout=1820)
        version = self.head_archive(key)
        if version is None or version["size"] != size or version["sha256"] != sha256:
            raise ValueError(f"Uploaded proof base checksum differs for {key}")
        return version

    def put_latest(self, key, manifest):
        self.request("publish", key, manifest=manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--credentials", type=Path)
    mode.add_argument("--signer")
    parser.add_argument("--signer-key", type=Path)
    parser.add_argument("--signer-known-hosts", type=Path)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--prefix", default=PREFIX)
    parser.add_argument("--region", default=os.environ["GOLDBACH_OSS_REGION"])
    parser.add_argument("--endpoint", default=ENDPOINT)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.signer:
        if not args.signer_key or not args.signer_known_hosts:
            parser.error("--signer requires --signer-key and --signer-known-hosts")
        storage = SignedOssStorage(args.signer, args.signer_key, args.signer_known_hosts,
                                   args.bucket, args.endpoint)
    else:
        storage = OssStorage(args.bucket, args.region, args.endpoint, args.credentials)
    logging.info("Goldbach proof base publication: %s",
                 publish(args.store, args.work, args.prefix.rstrip("/"), storage))


if __name__ == "__main__":
    main()
