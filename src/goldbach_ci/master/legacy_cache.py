"""Import legacy Goldbach CI `.olean` cache entries from `mirror.sqlite` and/or local `/var/cache/goldbach-lean-deps`.

Supports two zero-recompilation, strictly read-only reuse paths (usable independently or together):
1. `mirror_db` (`mirror.sqlite`): safe SQLite read-only backup snapshot -> registers legacy OSS keys
   (`maintenance/goldbach-main/cache-pool/v1/main/...`) directly in CI v4 `artifact_cache` (or server-side
   OSS `CopyObject` into repo-path keys with `--oss-copy`).
2. `local_legacy_dir` (`/var/cache/goldbach-lean-deps`) + `target_local_cache` (`/var/lib/goldbach-ci-v4/cache`):
   matches local `{legacy_key_64}.olean` files and hardlinks (zero extra disk, fallback copy across filesystems,
   or `--copy-local` for independent copies) into `target_local_cache/olean/{v4_key}.olean` for instant 0ms hits.

Matches both v3 (`b"goldbach-olean-v3"`) and legacy v2 (`b"goldbach-olean-v2:{image}:{threads}"`) cache keys
against project-owned base `.olean`s under `<lean_root>/.lake/build/lib/lean` (excluding Mathlib/Std).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

from ..shared.hashing import compute_cache_key, sha256_bytes, sha256_file
from ..shared.policy import LEAN_TOOLCHAIN_LOCKED, parse_imports_fast
from ..shared.protocol import ArtifactKind
from .db import MasterStore
from .scheduler import MasterRuntime
from .storage import OssStorage, StorageBackend

LOG = logging.getLogger("goldbach_ci.legacy_cache")

LOCK_FILES = ("lean-toolchain", "lake-manifest.json", "lakefile.toml")
OUTSIDE_IMPORT_RE = re.compile(rb"(?:^|\A\xef\xbb\xbf)import (Conjectures\.[A-Za-z0-9_.]+)[ \t]*\r?$", re.MULTILINE)
DEFAULT_LEGACY_IMAGES = (
    "docker.m.daocloud.io/jenkins/jenkins@sha256:4d85f6cf5a8939647921564952d12a5a761f32a3bc520c2f4e5c3cafa7ea660f",
)
DEFAULT_LEGACY_THREADS = (6, 4, 16)


@dataclass
class LegacyImportStats:
    total_modules: int = 0
    matched: int = 0
    registered: int = 0
    copied_on_oss: int = 0
    skipped_existing: int = 0
    local_matched: int = 0
    local_linked: int = 0
    local_skipped_existing: int = 0
    unmatched: int = 0
    total_bytes: int = 0
    local_total_bytes: int = 0


def _snapshot_sqlite(src: Path, dst: Path) -> None:
    """Safely snapshot a SQLite DB without interfering with live writers."""
    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=10.0)
    dst_conn = sqlite3.connect(str(dst))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def load_mirror_olean_index(mirror_db: Path) -> dict[str, dict[str, Any]]:
    """Load `{legacy_cache_key_64: receipt_dict}` for all `.olean` rows in `mirror.sqlite`."""
    index: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="gb-mirror-snap-") as tmp:
        snap = Path(tmp) / "mirror.sqlite"
        _snapshot_sqlite(mirror_db, snap)
        conn = sqlite3.connect(str(snap))
        try:
            for name, receipt_raw in conn.execute("SELECT name, receipt FROM artifacts WHERE name LIKE '%.olean'"):
                legacy_key = str(name)[:-6]
                try:
                    rec = json.loads(receipt_raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("key") and rec.get("sha256") and rec.get("size"):
                    index[legacy_key] = rec
        finally:
            conn.close()
    return index


def _load_project_base_digests(lean_root: Path) -> dict[str, bytes]:
    """Hash all project-owned `.olean` files under `<lean_root>/.lake/build/lib/lean` once."""
    lib = lean_root / ".lake" / "build" / "lib" / "lean"
    digests: dict[str, bytes] = {}
    if not lib.is_dir():
        return digests
    for p in sorted(lib.rglob("*.olean")):
        mod = ".".join(p.relative_to(lib).with_suffix("").parts)
        digests[mod] = bytes.fromhex(sha256_file(p))
    return digests


def compute_legacy_context(
    lean_root: Path,
    build_id: bytes,
    base_modules: list[str],
    *,
    base_digests: dict[str, bytes] | None = None,
    lock_digests: tuple[bytes, ...] | None = None,
) -> bytes:
    """Exact mirror of `lean_dep_cache.PinnedInputs.digest(build_id, scope)`."""
    digest = hashlib.sha256(build_id)
    if lock_digests is not None:
        for ld in lock_digests:
            digest.update(ld)
    else:
        for fname in LOCK_FILES:
            p = lean_root / fname
            if not p.is_file():
                raise FileNotFoundError(f"Missing lock file for legacy cache context: {p}")
            digest.update(hashlib.sha256(p.read_bytes()).digest())
    lib = lean_root / ".lake" / "build" / "lib" / "lean"
    for mod in sorted(set(base_modules)):
        if base_digests is not None and mod in base_digests:
            mod_hash = base_digests[mod]
        else:
            art = lib.joinpath(*mod.split(".")).with_suffix(".olean")
            if not art.is_file():
                raise FileNotFoundError(f"Missing project base .olean for {mod} under {lib}")
            mod_hash = bytes.fromhex(sha256_file(art))
        digest.update(mod.encode("utf-8") + b"\0")
        digest.update(mod_hash)
    return digest.digest()


def compute_legacy_dep_key(context_digest: bytes, module: str, source: bytes, earlier_keys: dict[str, str]) -> str:
    """Exact mirror of `lean_dep_cache.key(context_digest, module, source, earlier_keys)`."""
    digest = hashlib.sha256(context_digest + module.encode("utf-8") + b"\0" + hashlib.sha256(source).digest())
    for dep_b in OUTSIDE_IMPORT_RE.findall(source):
        dep_name = dep_b.decode("ascii")
        digest.update(bytes.fromhex(earlier_keys[dep_name]))
    return digest.hexdigest()


def _install_local_olean(src: Path, dst: Path, *, copy_local: bool) -> None:
    """Atomically install legacy `.olean` into CI v4 local cache via hardlink (or copy)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=".import-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.unlink(missing_ok=True)
        if not copy_local:
            try:
                os.link(src, tmp_path)
            except OSError:
                shutil.copyfile(src, tmp_path)
                if os.name == "posix":
                    os.chmod(tmp_path, 0o444)
        else:
            shutil.copyfile(src, tmp_path)
            if os.name == "posix":
                os.chmod(tmp_path, 0o444)
        os.replace(tmp_path, dst)
    finally:
        tmp_path.unlink(missing_ok=True)


async def import_legacy_mirror_cache(
    *,
    store: MasterStore | None,
    storage: StorageBackend | None,
    mirror_db: Path | None,
    lean_root: Path,
    community_sources: dict[str, bytes],
    base_snapshot_id: str = "",
    lean_version_id: str = LEAN_TOOLCHAIN_LOCKED,
    legacy_images: tuple[str, ...] = DEFAULT_LEGACY_IMAGES,
    legacy_threads: tuple[int, ...] = DEFAULT_LEGACY_THREADS,
    dry_run: bool = False,
    oss_copy: bool = False,
    local_legacy_dir: Path | None = None,
    target_local_cache: Path | None = None,
    copy_local: bool = False,
) -> LegacyImportStats:
    """Match community `.lean` modules against legacy `mirror.sqlite` and/or local legacy `.olean` directory."""
    stats = LegacyImportStats(total_modules=len(community_sources))
    mirror_index = load_mirror_olean_index(mirror_db) if mirror_db is not None else {}
    has_local = local_legacy_dir is not None and local_legacy_dir.is_dir()
    if (not mirror_index and not has_local) or not community_sources:
        stats.unmatched = len(community_sources)
        return stats

    # Pre-load lock files and project-owned base .olean hashes once
    lock_digests = tuple(hashlib.sha256((lean_root / fname).read_bytes()).digest() for fname in LOCK_FILES)
    base_digests = _load_project_base_digests(lean_root)

    # Build community dependency graph & project-owned base imports (strictly excluding Mathlib/Std)
    comm_deps: dict[str, list[str]] = {}
    proj_imps: dict[str, set[str]] = {}
    for mod, raw in community_sources.items():
        imps = parse_imports_fast(raw.decode("utf-8", errors="replace"))
        comm_deps[mod] = [i for i in imps if i in community_sources]
        proj_imps[mod] = {i for i in imps if i in base_digests}

    try:
        topo = list(TopologicalSorter(comm_deps).static_order())
    except CycleError:
        topo = sorted(community_sources)

    # Transitive project base imports per module (mirrors outside-pinned-imports.json)
    trans_proj: dict[str, set[str]] = {}
    for mod in topo:
        bset = set(proj_imps[mod])
        for dep in comm_deps[mod]:
            bset |= trans_proj.get(dep, set())
        trans_proj[mod] = bset

    # Compute CI v4 deterministic cache keys
    v4_keys: dict[str, str] = {}
    for mod in topo:
        dep_keys = [v4_keys[d] for d in comm_deps[mod] if d in v4_keys]
        v4_keys[mod] = compute_cache_key(
            base_snapshot_id=base_snapshot_id,
            lean_version_id=lean_version_id,
            module=mod,
            source_sha256=sha256_bytes(community_sources[mod]),
            direct_import_keys=dep_keys,
        )

    # Ordered list of legacy build IDs, newest v3 first
    profiles: list[bytes] = [b"goldbach-olean-v3"]
    for img in legacy_images:
        for th in legacy_threads:
            profiles.append(f"goldbach-olean-v2:{img}:{th}".encode())

    ctx_cache: dict[tuple[bytes, frozenset[str]], bytes] = {}

    def _get_ctx(bid: bytes, scope: frozenset[str]) -> bytes:
        ck = (bid, scope)
        if ck not in ctx_cache:
            ctx_cache[ck] = compute_legacy_context(
                lean_root,
                bid,
                sorted(scope),
                base_digests=base_digests,
                lock_digests=lock_digests,
            )
        return ctx_cache[ck]

    legacy_keys_by_profile: dict[bytes, dict[str, str]] = {bid: {} for bid in profiles}
    target_olean_dir = (target_local_cache.resolve() / "olean") if target_local_cache is not None else None

    for mod in topo:
        raw = community_sources[mod]
        matched_rec: dict[str, Any] | None = None
        matched_local: Path | None = None
        scope = frozenset(trans_proj[mod])
        for bid in profiles:
            prof_map = legacy_keys_by_profile[bid]
            if any(d not in prof_map for d in comm_deps[mod]):
                continue
            ctx = _get_ctx(bid, scope)
            try:
                lkey = compute_legacy_dep_key(ctx, mod, raw, prof_map)
            except KeyError:
                continue
            prof_map[mod] = lkey
            if matched_rec is None and lkey in mirror_index:
                matched_rec = mirror_index[lkey]
            if matched_local is None and has_local and local_legacy_dir is not None:
                cand = local_legacy_dir / f"{lkey}.olean"
                if cand.is_file():
                    matched_local = cand

        if matched_rec is None and matched_local is None:
            stats.unmatched += 1
            continue

        v4_key = v4_keys[mod]

        # Path 1: Register OSS receipt in Master artifact_cache
        if matched_rec is not None:
            stats.matched += 1
            size_bytes = int(matched_rec["size"])
            file_sha = str(matched_rec["sha256"])
            src_key = str(matched_rec["key"])
            stats.total_bytes += size_bytes

            if store is not None:
                if store.lookup_cache_object(v4_key, ArtifactKind.OLEAN) is not None:
                    stats.skipped_existing += 1
                else:
                    target_key = src_key
                    if oss_copy and not dry_run and isinstance(storage, OssStorage):
                        dst_key = MasterRuntime.cache_storage_key(ArtifactKind.OLEAN, v4_key, mod)
                        await storage.copy_object(src_key, dst_key)
                        target_key = dst_key
                        stats.copied_on_oss += 1

                    if not dry_run:
                        store.register_cache_object(
                            cache_key=v4_key,
                            kind=ArtifactKind.OLEAN,
                            module=mod,
                            base_snapshot_id=base_snapshot_id,
                            storage_key=target_key,
                            size_bytes=size_bytes,
                            sha256=file_sha,
                        )
                        stats.registered += 1

        # Path 2: Hardlink/copy local legacy .olean into CI v4 shared worker cache
        if matched_local is not None:
            stats.local_matched += 1
            stats.local_total_bytes += matched_local.stat().st_size
            if target_olean_dir is not None:
                dst = target_olean_dir / f"{v4_key}.olean"
                if dst.is_file():
                    stats.local_skipped_existing += 1
                elif not dry_run:
                    _install_local_olean(matched_local, dst, copy_local=copy_local)
                    stats.local_linked += 1

    return stats
