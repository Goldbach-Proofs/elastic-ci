"""Shared host-local content-addressed cache (.olean / .leck) with atomic writes and LRU pruning."""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from ..shared.hashing import sha256_file
from ..shared.protocol import ArtifactKind


class SharedLocalCache:
    """Content-addressed cache directory safely shared by all Workers on the same host."""

    def __init__(self, root_dir: Path, *, max_gb: float = 100.0) -> None:
        self.root = root_dir.resolve()
        self.olean_dir = self.root / "olean"
        self.leck_records_dir = self.root / "leck" / "records"
        self.leck_objects_dir = self.root / "leck" / "objects"
        self.max_bytes = int(max(0.5, max_gb) * (1024**3))
        for d in (self.olean_dir, self.leck_records_dir, self.leck_objects_dir):
            d.mkdir(parents=True, exist_ok=True)

    def path_for(self, kind: ArtifactKind, cache_key: str) -> Path:
        if kind == ArtifactKind.OLEAN:
            return self.olean_dir / f"{cache_key}.olean"
        if kind == ArtifactKind.LECK_RECORD:
            # Place portable .leck.tar.gz side-by-side with {cache_key}.olean (same layout as OSS)
            return self.olean_dir / f"{cache_key}.leck.tar.gz"
        if kind == ArtifactKind.LECK_OBJECT:
            return self.leck_objects_dir / cache_key
        return self.root / f"{cache_key}.bin"

    def get(self, kind: ArtifactKind, cache_key: str, *, expected_sha256: str | None = None) -> Path | None:
        p = self.path_for(kind, cache_key)
        if not p.is_file() or p.is_symlink():
            return None
        if expected_sha256 and sha256_file(p) != expected_sha256:
            p.unlink(missing_ok=True)
            return None
        try:
            os.utime(p, None)
        except OSError:
            pass
        return p

    def put_from_file(self, kind: ArtifactKind, cache_key: str, src: Path) -> Path:
        dst = self.path_for(kind, cache_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file():
            return dst
        fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=".cache-")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp_path)
            if os.name == "posix":
                os.chmod(tmp_path, 0o444)
            os.replace(tmp_path, dst)
        finally:
            tmp_path.unlink(missing_ok=True)
        return dst

    def put_bytes(self, kind: ArtifactKind, cache_key: str, data: bytes) -> Path:
        dst = self.path_for(kind, cache_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=dst.parent, prefix=".cache-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            if os.name == "posix":
                os.chmod(tmp_name, 0o444)
            os.replace(tmp_name, dst)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        return dst

    def link_or_copy(self, src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() or dst.is_symlink():
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)

    def prune_lru(self) -> int:
        """Evict oldest cached files when total size exceeds max_bytes. Returns evicted count."""
        entries: list[tuple[int, int, Path]] = []
        total = 0
        for d in (self.olean_dir, self.leck_records_dir, self.leck_objects_dir):
            if not d.is_dir():
                continue
            for p in d.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                try:
                    st = p.stat()
                    entries.append((st.st_mtime_ns, st.st_size, p))
                    total += st.st_size
                except FileNotFoundError:
                    continue
        if total <= self.max_bytes:
            return 0
        entries.sort(key=lambda x: x[0])
        evicted = 0
        for _, size, p in entries:
            if total <= self.max_bytes:
                break
            try:
                p.unlink(missing_ok=True)
                total -= size
                evicted += 1
            except OSError:
                pass
        return evicted
