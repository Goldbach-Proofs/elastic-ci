"""Mirror accepted Goldbach dependency artifacts and install verified cache grants."""

import argparse
import concurrent.futures
import fcntl
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, suppress
from pathlib import Path
from urllib.parse import urlsplit

from lean_dep_cache import (
    COMMUNITY_CACHE_LIMIT,
    context,
    dependency_keys,
    key,
    native_build_id,
    prune_community,
)

BUCKET = os.environ["GOLDBACH_OSS_BUCKET"]
ENDPOINT = os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"]
HOST = f"{BUCKET}.{urlsplit(ENDPOINT).hostname}"
PREFIX = "maintenance/goldbach-main/cache-pool/v1/main"
STAGING_PREFIX = "maintenance/goldbach-main/cache-pool/v1/staging"
WORKER = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
FILENAME = re.compile(r"([a-f0-9]{64})\.(olean|kproof)")
SHA = re.compile(r"[a-f0-9]{64}")
MAX_OBJECT_BYTES = 512 * 1024**2
PLAN_LIMIT_BYTES = 1024**3
PLAN_LIMIT_OBJECTS = 48
RESIDENT_OBJECT_BYTES = 32 * 1024**2
INTERNAL_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
)))
LOG = logging.getLogger(__name__)


def object_key(name, digest):
    match = FILENAME.fullmatch(name)
    if not match or not SHA.fullmatch(digest):
        raise ValueError("Invalid Goldbach cache identity")
    return f"{PREFIX}/{match[1]}/{digest}.{match[2]}"


def staging_object_key(worker, name, digest):
    match = FILENAME.fullmatch(name)
    if not WORKER.fullmatch(worker or "") or not match or not SHA.fullmatch(digest):
        raise ValueError("Invalid Goldbach staging cache identity")
    return f"{STAGING_PREFIX}/{worker}/{match[1]}/{digest}.{match[2]}"


def validate_record(record):
    if (type(record["size"]) is not int or not 0 < record["size"] <= MAX_OBJECT_BYTES
            or record["key"] != object_key(record["name"], record["sha256"])):
        raise ValueError("Invalid Goldbach cache descriptor")


def validate_staging_record(record, *, worker=None):
    owner = record.get("worker")
    if worker is not None and owner != worker:
        raise ValueError("Goldbach staging descriptor worker mismatch")
    if (type(record.get("size")) is not int or not 0 < record["size"] <= MAX_OBJECT_BYTES
            or record.get("key") != staging_object_key(owner, record.get("name", ""), record.get("sha256", ""))):
        raise ValueError("Invalid Goldbach staging cache descriptor")


def private_peer():
    addresses = {item[4][0] for item in socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)}
    if not addresses or not all(any(ipaddress.ip_address(a) in n for n in INTERNAL_NETWORKS) for a in addresses):
        raise ValueError("Hangzhou OSS did not resolve to its internal network")
    return min(addresses)


def transfer(method, path, record, grant, *, seconds=28, staging=False):
    """Pin DNS before connecting. Pass temporary authorization on curl stdin."""
    if staging:
        validate_staging_record(record)
    else:
        validate_record(record)
    url = urlsplit(grant["url"])
    if (url.scheme, url.netloc, url.path, url.fragment) != ("https", HOST, "/" + record["key"], ""):
        raise ValueError("Unexpected Hangzhou OSS transfer endpoint or key")
    config = "url = " + json.dumps(grant["url"]) + "\n"
    for name, value in grant.get("headers", {}).items():
        if not re.fullmatch(r"[A-Za-z0-9-]+", name) or "\r" in value or "\n" in value:
            raise ValueError("Invalid signed storage header")
        config += "header = " + json.dumps(f"{name}: {value}") + "\n"
    peer = private_peer()
    args = ["curl", "-q", "--silent", "--fail", "--noproxy", "*", "--proto", "=https", "--config", "-",
            "--connect-timeout", "5", "--max-time", str(seconds), "--resolve", f"{HOST}:443:{peer}",
            "--write-out", "%{http_code} %{remote_ip}"]
    if method == "PUT":
        args += ["--upload-file", str(path), "--output", "/dev/null"]
    elif method == "GET":
        args += ["--max-filesize", str(record["size"]), "--output", str(path)]
    else:
        raise ValueError("Invalid OSS transfer method")
    reply = subprocess.run(args, input=config, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=seconds + 3)
    if reply.returncode or reply.stdout.split() != ["200", peer]:
        raise OSError("Internal OSS transfer failed")


def install(cache, local_name, record, grant):
    """Make complete verified downloads visible under their native cache key."""
    if not FILENAME.fullmatch(local_name) or local_name.rsplit(".", 1)[1] != record["name"].rsplit(".", 1)[1]:
        raise ValueError("Invalid local Goldbach cache name")
    destination = cache / local_name
    if destination.is_symlink():
        raise ValueError("Unexpected link in Goldbach cache")
    if destination.is_file():
        return "local"
    with tempfile.NamedTemporaryFile(dir=cache) as pending:
        path = Path(pending.name)
        transfer("GET", path, record, grant)
        with path.open("rb") as stream:
            if (path.stat().st_size != record["size"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != record["sha256"]):
                raise ValueError("Goldbach cache transfer checksum mismatch")
        path.chmod(0o444)
        try:
            os.link(path, destination)
        except FileExistsError:
            return "local"
    return "remote"


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def main_build_id(image, threads):
    if not re.fullmatch(r"[a-zA-Z0-9._/:-]+@sha256:[0-9a-f]{64}", image) or threads not in (6, 16):
        raise ValueError("Unknown authoritative Lean cache profile")
    return f"goldbach-olean-v2:{image}:{threads}".encode()


def plan(device_state, signer, base, work, toolchain, *, image, threads):
    """Issue a short-lived grant only for the guard's ordered import closure."""
    requested = dependency_keys(base, work, main_build_id(image, threads))
    records = []
    total = 0
    with closing(sqlite3.connect((device_state / "mirror.sqlite").as_uri() + "?mode=ro", uri=True,
                                 timeout=3)) as db:
        for cache_key in requested.values():
            for ext in ("olean", "kproof"):
                name = f"{cache_key}.{ext}"
                row = db.execute("SELECT receipt FROM artifacts WHERE name = ?", (name,)).fetchone()
                if row is None:
                    continue
                record = json.loads(row[0])
                validate_record(record)
                if ext == "kproof" and record["size"] > RESIDENT_OBJECT_BYTES:
                    continue
                if len(records) >= PLAN_LIMIT_OBJECTS or total + record["size"] > PLAN_LIMIT_BYTES:
                    continue
                total += record["size"]
                records.append(record)
    grants = signer.request("cache-get-batch", PREFIX, records=records) if records else []
    return {"schema": 1, "image": image, "threads": threads,
            "lean_sha256": hash_file(toolchain / "bin/lean").hex(),
            "objects": [{"record": record, "grant": grant}
                        for record, grant in zip(records, grants, strict=True)]}


def plan_native(device_state, signer, base, work, toolchain, *, cpus):
    """Issue a short-lived grant directly by native cache keys (schema 2, .olean only)."""
    if type(cpus) is not int or not 1 <= cpus <= 64:
        raise ValueError("Invalid native Lean CPU count")
    requested = dependency_keys(base, work, native_build_id(toolchain, cpus))
    records = []
    total = 0
    with closing(sqlite3.connect((device_state / "mirror.sqlite").as_uri() + "?mode=ro", uri=True,
                                 timeout=3)) as db:
        has_native = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_artifacts'"
        ).fetchone() is not None
        if has_native:
            for cache_key in requested.values():
                name = f"{cache_key}.olean"
                row = db.execute("SELECT receipt FROM native_artifacts WHERE name = ?", (name,)).fetchone()
                if row is None:
                    continue
                record = json.loads(row[0])
                validate_record(record)
                if len(records) >= PLAN_LIMIT_OBJECTS or total + record["size"] > PLAN_LIMIT_BYTES:
                    continue
                total += record["size"]
                records.append(record)
    grants = signer.request("cache-get-batch", PREFIX, records=records) if records else []
    return {
        "schema": 2,
        "cpus": cpus,
        "lean_sha256": hash_file(toolchain / "bin/lean").hex(),
        "objects": [{"record": record, "grant": grant}
                    for record, grant in zip(records, grants, strict=True)],
    }


def prime(cache, work, base, toolchain, cpus, offer):
    """Fetch missing .olean objects (schema 1 aliased or schema 2 native-keyed) and protect active inputs."""
    stats = {"local": 0, "remote": 0, "miss": 0, "errors": 0}
    started = time.monotonic()
    try:
        lean = hash_file(toolchain / "bin/lean")
        schema = offer["schema"]
        if schema not in (1, 2) or offer["lean_sha256"] != lean.hex() or len(offer["objects"]) > PLAN_LIMIT_OBJECTS:
            raise ValueError("Cache plan toolchain or schema mismatch")
        native = dependency_keys(base, work, native_build_id(toolchain, cpus))
        if schema == 1:
            main = dependency_keys(base, work, main_build_id(offer["image"], offer["threads"]))
            aliases = {main[name]: native[name] for name in main}
        else:
            if offer.get("cpus") != cpus:
                raise ValueError("Native cache plan CPU count mismatch")
            aliases = {native_key: native_key for native_key in native.values()}
        choices = {}
        for item in offer["objects"]:
            record = item["record"]
            validate_record(record)
            identity, kind = FILENAME.fullmatch(record["name"]).groups()
            if identity not in aliases or (identity, kind) in choices:
                raise ValueError("Cache grant does not match the prepared dependency closure")
            if schema == 2 and kind != "olean":
                raise ValueError("Native cache plan only accepts .olean objects")
            choices[identity, kind] = item
    except (OSError, ValueError, TypeError, KeyError) as error:
        LOG.warning("Ignoring unusable cache plan (%s)", type(error).__name__)
        return {**stats, "errors": 1}

    protected = set(native.values())
    space = os.statvfs(cache)
    budget = min(PLAN_LIMIT_BYTES, max(0, space.f_bavail * space.f_frsize - COMMUNITY_CACHE_LIMIT))
    fetches = []
    for offer_key, native_key in aliases.items():
        filename = native_key + ".olean"
        existing = cache / filename
        if existing.is_file() and not existing.is_symlink():
            with suppress(OSError):
                os.utime(existing)
            stats["local"] += 1
        elif (offer_key, "olean") in choices:
            fetches.append((cache, filename, choices[offer_key, "olean"]))
        else:
            stats["miss"] += 1

    try:
        accepted = []
        for target, filename, item in fetches:
            if budget >= item["record"]["size"]:
                budget -= item["record"]["size"]
                accepted.append((target, filename, item))
            else:
                stats["miss"] += 1

        def fetch(job):
            target, filename, item = job
            try:
                return target, install(target, filename, item["record"], item["grant"])
            except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
                return target, "errors"

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            for _, outcome in pool.map(fetch, accepted):
                stats[outcome] += 1
        prune_community(cache, protected=protected)
    finally:
        LOG.info("Goldbach dependency cache prefetch %s", json.dumps({**stats,
                 "elapsed_seconds": round(time.monotonic() - started, 3)}))
    return stats


def catalogue(path):
    db = sqlite3.connect(path, timeout=3)
    db.execute("""CREATE TABLE IF NOT EXISTS artifacts(
        name TEXT PRIMARY KEY, stamp TEXT NOT NULL, receipt TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS native_artifacts(
        name TEXT PRIMARY KEY, stamp TEXT NOT NULL, receipt TEXT NOT NULL
    )""")
    return db


def stage_upload(cache, signer, worker, items, *, seconds=28):
    """Upload worker-built artifacts to the untrusted staging prefix for post-replay promotion."""
    if not WORKER.fullmatch(worker or ""):
        raise ValueError("Invalid worker identity for cache staging")
    from publish_proof_base import archive_checksums

    receipts = []
    for item in items:
        if isinstance(item, tuple):
            name, path = item
        else:
            name, path = item, Path(cache) / item
        path = Path(path)
        if not FILENAME.fullmatch(name) or path.is_symlink() or not path.is_file():
            continue
        size, digest, md5 = archive_checksums(path)
        if not 0 < size <= MAX_OBJECT_BYTES:
            continue
        record = {
            "worker": worker,
            "name": name,
            "size": size,
            "sha256": digest,
            "key": staging_object_key(worker, name, digest),
        }
        reply = signer.request("worker-cache-put", record["key"], record=record, md5=md5)
        if "url" in reply:
            transfer("PUT", path, record, reply, seconds=seconds, staging=True)
            reply = signer.request("worker-cache-head", record["key"], record=record)
        if reply.get("version"):
            receipts.append({**record, "version": reply["version"]})
    return receipts


def promote_staged(device_state, signer, staged_records):
    """Promote worker-staged artifacts to the trusted prefix ONLY after kernel replay succeeds."""
    device_state = Path(device_state)
    promoted = errors = 0
    with (device_state / "mirror.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with catalogue(device_state / "mirror.sqlite") as db:
            for source_record in staged_records:
                try:
                    validate_staging_record(source_record)
                    target = {
                        "name": source_record["name"],
                        "size": source_record["size"],
                        "sha256": source_record["sha256"],
                        "key": object_key(source_record["name"], source_record["sha256"]),
                    }
                    reply = signer.request(
                        "cache-promote",
                        target["key"],
                        source_record=source_record,
                        record=target,
                    )
                    version = reply.get("version")
                    if not isinstance(version, str) or not 1 <= len(version) <= 128:
                        raise ValueError("Unconfirmed cache promotion")
                    receipt = {**target, "version": version}
                    stamp = json.dumps(["promoted", source_record["worker"], source_record["sha256"]])
                    with db:
                        db.execute("INSERT OR REPLACE INTO native_artifacts VALUES(?,?,?)",
                                   (target["name"], stamp, json.dumps(receipt)))
                    promoted += 1
                except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
                    LOG.warning("Failed to promote staged cache artifact (%s)", type(exc).__name__)
                    errors += 1
    return {"promoted": promoted, "errors": errors}


def identity(info):
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def publish(cache, device_state, signer, *, seconds=105, max_files=75, names=None):
    """Sync in bounded batches, revisiting only changed authoritative files."""
    with (device_state / "mirror.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with catalogue(device_state / "mirror.sqlite") as db:
            current = dict(db.execute("SELECT name, stamp FROM artifacts"))
            entries = []
            for path in cache.iterdir():
                if not FILENAME.fullmatch(path.name) or (names is not None and path.name not in names) or path.is_symlink():
                    continue
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                if path.is_file() and 0 < info.st_size <= MAX_OBJECT_BYTES and current.get(path.name) != identity(info):
                    entries.append((info.st_mtime_ns, path, identity(info)))
            entries.sort(reverse=True)
            deadline = time.monotonic() + seconds
            count = size = errors = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                eligible = entries[:max_files]
                for offset in range(0, len(eligible), 6):
                    seconds_left = deadline - time.monotonic()
                    if seconds_left < 30:
                        break
                    result = pool.map(lambda item: copy_artifact(item, signer, deadline), eligible[offset:offset + 6])
                    for item in result:
                        if item is None:
                            errors += 1
                            continue
                        name, stamp, receipt = item
                        with db:
                            db.execute("INSERT OR REPLACE INTO artifacts VALUES(?,?,?)",
                                       (name, stamp, json.dumps(receipt)))
                        count += 1
                        size += receipt["size"]
            return {"objects": count, "bytes": size, "errors": errors, "pending": len(entries) - count}


def copy_artifact(item, signer, deadline):
    from publish_proof_base import archive_checksums

    _, path, stamp = item
    try:
        if deadline - time.monotonic() < 16:
            return None
        size, digest, md5 = archive_checksums(path)
        if identity(path.stat()) != stamp:
            return None
        record = {"size": size, "sha256": digest, "name": path.name, "key": object_key(path.name, digest)}
        reply = signer.request("cache-put", record["key"], record=record, md5=md5)
        if "url" in reply:
            left = int(deadline - time.monotonic())
            if left < 12:
                return None
            transfer("PUT", path, record, reply, seconds=min(28, left - 4))
            reply = signer.request("cache-head", record["key"], record=record)
        if not reply.get("version") or identity(path.stat()) != stamp:
            return None
        return path.name, stamp, {**record, "version": reply["version"]}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        LOG.warning("Cache mirror retry for %s (%s)", path.name, type(exc).__name__)
        return None


def main():
    from publish_proof_base import SignedOssStorage

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--signer", required=True)
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--known-hosts", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=105)
    parser.add_argument("--max-files", type=int, default=75)
    parser.add_argument("--object-name", action="append", help="Reconcile selected authoritative cache objects")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not 30 <= args.seconds <= 120 or not 1 <= args.max_files <= 96:
        parser.error("Cache mirror lease or batch exceeds its operating bounds")
    if args.object_name is not None and any(not FILENAME.fullmatch(name) for name in args.object_name):
        parser.error("An invalid Goldbach cache object name was specified")
    signer = SignedOssStorage(args.signer, args.identity, args.known_hosts, BUCKET, ENDPOINT)
    print(json.dumps(publish(args.cache, args.state, signer, seconds=args.seconds, max_files=args.max_files,
                             names=set(args.object_name) if args.object_name is not None else None)))


if __name__ == "__main__":
    main()
