"""Share compiled community dependencies across isolated proof checks."""

import hashlib
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

OUTSIDE_IMPORT = re.compile(
    rb"^import (Conjectures\.[A-Za-z0-9_.]+)[ \t]*\r?$", re.MULTILINE,
)
LOCK_FILES = ("lean-toolchain", "lake-manifest.json", "lakefile.toml")
COMMUNITY_CACHE_LIMIT = 10 * 1024**3


def proof_base_revision(base):
    merged = base / "PROOF_MERGE_REVISION"
    return merged if merged.is_file() else base / "REVISION"


def prune_community(cache, *, limit=COMMUNITY_CACHE_LIMIT, free_floor=COMMUNITY_CACHE_LIMIT):
    """Trim a worker's community objects under its single-job lock."""
    entries = []
    for path in cache.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}\.olean", path.name) and not path.is_symlink() and path.is_file():
            info = path.stat()
            entries.append((info.st_mtime_ns, path, info.st_size))
    excess = max(sum(size for _, _, size in entries) - limit, free_floor - shutil.disk_usage(cache).free)
    for _, path, size in sorted(entries):
        if excess <= 0:
            break
        path.unlink()
        path.with_suffix(".lock").unlink(missing_ok=True)
        excess -= size
    return shutil.disk_usage(cache).free >= free_floor


def context(project, work, build_id):
    digest = hashlib.sha256(build_id)
    for name in LOCK_FILES:
        digest.update(hashlib.sha256((project / name).read_bytes()).digest())
    for module in sorted((work / "base-imports.txt").read_text().splitlines()):
        artifact = project.joinpath(".lake", "build", "lib", "lean", *module.split(".")).with_suffix(".olean")
        digest.update(module.encode() + b"\0")
        with artifact.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.digest()


def key(context_digest, module, source, earlier_keys):
    digest = hashlib.sha256(context_digest + module.encode() + b"\0")
    digest.update(hashlib.sha256(source).digest())
    # The guard only accepts one bare import per line in outside sources.
    for name in OUTSIDE_IMPORT.findall(source):
        digest.update(bytes.fromhex(earlier_keys[name.decode("ascii")]))
    return digest.hexdigest()


def store_cached(cache, module, cache_key, artifact, *, kproof_artifact=None):
    import fcntl

    stored = cache / (cache_key + ".olean")
    stored_kproof = cache / (cache_key + ".kproof") if kproof_artifact is not None else None
    if stored.is_file() and (stored_kproof is None or stored_kproof.is_file()):
        return False
    wrote = False
    with (cache / (cache_key + ".lock")).open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not stored.is_file():
            with tempfile.NamedTemporaryFile(dir=cache) as pending:
                shutil.copyfile(artifact, pending.name)
                os.chmod(pending.name, 0o444)
                os.link(Path(pending.name), stored)
            wrote = True
        if stored_kproof is not None and kproof_artifact.is_file() and not stored_kproof.is_file():
            with tempfile.NamedTemporaryFile(dir=cache) as pending:
                shutil.copyfile(kproof_artifact, pending.name)
                os.chmod(pending.name, 0o444)
                os.link(Path(pending.name), stored_kproof)
            wrote = True
    if wrote:
        logging.info("Lean dependency cache stored accepted module: %s", module)
    return wrote


def compile_cached(cache, module, cache_key, artifact, build, *, kproof_artifact=None, build_kproof=None,
                   touch_hit=False):
    import fcntl

    stored = cache / (cache_key + ".olean")
    stored_kproof = cache / (cache_key + ".kproof") if kproof_artifact is not None else None
    # Entries are published atomically and never modified. Warm readers can run
    # concurrently, while the lock below serializes builds of the same key.
    if stored.is_file() and (stored_kproof is None or stored_kproof.is_file()):
        shutil.copyfile(stored, artifact)
        if touch_hit:
            os.utime(stored)
        if stored_kproof is not None:
            shutil.copyfile(stored_kproof, kproof_artifact)
        logging.info("Lean dependency cache hit: %s", module)
        return
    with (cache / (cache_key + ".lock")).open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not stored.is_file():
            logging.info("Lean dependency cache miss: %s", module)
            build()
            with tempfile.NamedTemporaryFile(dir=cache) as pending:
                shutil.copyfile(artifact, pending.name)
                os.chmod(pending.name, 0o444)
                # Link only a complete artifact, leaving no partially written cache entry.
                os.link(Path(pending.name), stored)
        else:
            shutil.copyfile(stored, artifact)
            if touch_hit:
                os.utime(stored)
            logging.info("Lean dependency cache hit: %s", module)
        if stored_kproof is not None:
            if not stored_kproof.is_file() and build_kproof is not None:
                build_kproof()
                if kproof_artifact.is_file():
                    with tempfile.NamedTemporaryFile(dir=cache) as pending:
                        shutil.copyfile(kproof_artifact, pending.name)
                        os.chmod(pending.name, 0o444)
                        os.link(Path(pending.name), stored_kproof)
            elif stored_kproof.is_file():
                shutil.copyfile(stored_kproof, kproof_artifact)
