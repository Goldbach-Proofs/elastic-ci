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
COMMUNITY_KPROOF_LIMIT = 2 * 1024**3
HEX64 = re.compile(r"[0-9a-f]{64}")


def proof_base_revision(base):
    merged = base / "PROOF_MERGE_REVISION"
    return merged if merged.is_file() else base / "REVISION"


def native_build_id(toolchain, cpus):
    """Build a revision-independent native cache profile for Lean artifacts.

    base-imports.txt covers the full transitive closure of project base modules
    and context() hashes LOCK_FILES plus every base-imports .olean, so
    proof_base_revision is unnecessary and would invalidate warm worker caches
    on unrelated proof merges.
    """
    with (Path(toolchain) / "bin/lean").open("rb") as stream:
        lean_digest = hashlib.file_digest(stream, "sha256").digest()
    return f"goldbach-olean-native-v2:{cpus}:".encode() + lean_digest


def kproof_content_key(toolchain, module, source):
    """Toolchain-bound content key for controller-verified .kproof reuse across imports."""
    with (Path(toolchain) / "bin/lean").open("rb") as stream:
        lean_digest = hashlib.file_digest(stream, "sha256").digest()
    digest = hashlib.sha256(b"goldbach-kproof-v1:" + lean_digest + b"\0" + module.encode() + b"\0")
    digest.update(hashlib.sha256(source).digest())
    return digest.hexdigest()


def dependency_keys(base, work, build_id):
    from verdict_manifest import PROOF_MODULE, module_path

    project = Path(base) / "lean"
    digest = context(project, Path(work), build_id)
    dependencies = {}
    for name in (Path(work) / "outside-build-order.txt").read_text().splitlines():
        if not PROOF_MODULE.fullmatch(name) or name in dependencies:
            raise ValueError("Invalid prepared community dependency")
        source = (project / module_path(name)).read_bytes()
        dependencies[name] = key(digest, name, source, dependencies)
    return dependencies


def _protected_filenames(protected):
    names = set()
    for item in protected or ():
        value = str(item)
        names.add(value)
        if HEX64.fullmatch(value):
            names.add(value + ".olean")
            names.add(value + ".kproof")
    return names


def prune_community(cache, *, limit=COMMUNITY_CACHE_LIMIT, free_floor=COMMUNITY_CACHE_LIMIT,
                    protected=(), kproof_limit=COMMUNITY_KPROOF_LIMIT):
    """Trim a worker's community objects under its single-job lock without evicting active inputs."""
    cache = Path(cache)
    protected_names = _protected_filenames(protected)
    entries = []
    present_stems = set()
    locks = []
    for path in cache.iterdir():
        if path.is_symlink():
            continue
        if re.fullmatch(r"[0-9a-f]{64}\.olean", path.name) and path.is_file():
            info = path.stat()
            present_stems.add(path.stem)
            entries.append((info.st_mtime_ns, path, info.st_size))
        elif re.fullmatch(r"[0-9a-f]{64}\.kproof", path.name) and path.is_file():
            present_stems.add(path.stem)
        elif re.fullmatch(r"[0-9a-f]{64}\.lock", path.name) and path.is_file():
            locks.append(path)
    for lock in locks:
        if lock.stem not in present_stems and lock.stem not in protected_names:
            lock.unlink(missing_ok=True)
    excess = max(sum(size for _, _, size in entries) - limit, free_floor - shutil.disk_usage(cache).free)
    for _, path, size in sorted(entries):
        if excess <= 0:
            break
        if path.name in protected_names:
            continue
        path.unlink()
        path.with_suffix(".lock").unlink(missing_ok=True)
        excess -= size
    resident = cache / "kproof"
    if resident.is_dir() and not resident.is_symlink():
        kproofs = []
        for path in resident.iterdir():
            if not path.is_symlink() and re.fullmatch(r"[0-9a-f]{64}\.kproof", path.name) and path.is_file():
                info = path.stat()
                kproofs.append((info.st_mtime_ns, path, info.st_size))
        kproof_excess = max(sum(size for _, _, size in kproofs) - kproof_limit,
                            free_floor - shutil.disk_usage(cache).free)
        for _, path, size in sorted(kproofs):
            if kproof_excess <= 0:
                break
            if path.name in protected_names:
                continue
            path.unlink()
            kproof_excess -= size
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
