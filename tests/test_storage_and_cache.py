"""Unit tests for repo-path OSS layout, paired Leck bundles, trust gating, and local shared cache."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

from goldbach_ci.master.db import MasterStore
from goldbach_ci.master.git_repo import ProofRepoManager
from goldbach_ci.master.scheduler import MasterRuntime
from goldbach_ci.master.storage import LocalStorage, OssStorage
from goldbach_ci.shared.config import MasterConfig
from goldbach_ci.shared.protocol import ArtifactDescriptor, ArtifactKind, JobKind, TrustLevel, Verdict
from goldbach_ci.worker.cache import SharedLocalCache
from goldbach_ci.worker.leck_runner import (
    compute_baseline_identity,
    export_module_leck_bundle,
    install_leck_bundle,
)


def test_repo_path_cache_storage_key_layout() -> None:
    ck = "a" * 64
    assert (
        MasterRuntime.cache_storage_key(ArtifactKind.OLEAN, ck, "Conjectures.Goldbach.Thm1")
        == f"artifacts/Conjectures/Goldbach/Thm1/{ck}.olean"
    )
    assert (
        MasterRuntime.cache_storage_key(ArtifactKind.LECK_RECORD, ck, "Conjectures.Goldbach.Thm1")
        == f"artifacts/Conjectures/Goldbach/Thm1/{ck}.leck.tar.gz"
    )
    # Fallback when module name is omitted
    assert MasterRuntime.cache_storage_key(ArtifactKind.OLEAN, ck) == f"cache/olean/{ck}.olean"
    assert MasterRuntime.cache_storage_key(ArtifactKind.LECK_RECORD, ck) == f"cache/leck/records/{ck}.leck.tar.gz"


def test_oss_storage_full_key_prefixing() -> None:
    oss = OssStorage(
        bucket="ai4s-artifacts-hz-69e8sdcn",
        endpoint="https://oss-cn-hangzhou-internal.aliyuncs.com",
        prefix="maintenance/goldbach-main/ci-v4",
        access_key_id="dummy-ak",
        access_key_secret="dummy-sk",
    )
    assert (
        oss._full_key("artifacts/Conjectures/Goldbach/Thm1/abc.olean")
        == "maintenance/goldbach-main/ci-v4/artifacts/Conjectures/Goldbach/Thm1/abc.olean"
    )
    # Already-prefixed keys are not double-prefixed
    already = "maintenance/goldbach-main/ci-v4/artifacts/Conjectures/Goldbach/Thm1/abc.olean"
    assert oss._full_key(already) == already


def test_baseline_identity_is_machine_portable(tmp_path: Path) -> None:
    base_a = tmp_path / "host-a" / "base"
    base_b = tmp_path / "mnt" / "nvme" / "base"
    for base in (base_a, base_b):
        lean = base / "lean"
        (lean / ".lake" / "build" / "lib" / "lean").mkdir(parents=True)
        (lean / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean").mkdir(parents=True)
        (lean / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
        (lean / "lakefile.toml").write_text('name = "goldbach"\n', encoding="utf-8")
        (base / "BASELINE_IDENTITY").write_text("snap-v4360\n", encoding="ascii")

    id_a = compute_baseline_identity(
        base_a,
        [
            base_a / "lean" / ".lake" / "build" / "lib" / "lean",
            base_a / "lean" / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean",
        ],
        ["Mathlib", "ResearchSupport.Defs"],
    )
    id_b = compute_baseline_identity(
        base_b,
        [
            base_b / "lean" / ".lake" / "build" / "lib" / "lean",
            base_b / "lean" / ".lake" / "packages" / "mathlib" / ".lake" / "build" / "lib" / "lean",
        ],
        ["Mathlib", "ResearchSupport.Defs"],
    )
    assert id_a == id_b


def test_leck_bundle_export_install_and_tamper_rejection(tmp_path: Path) -> None:
    src_store = tmp_path / "leck-src"
    (src_store / "objects").mkdir(parents=True)
    (src_store / "records").mkdir(parents=True)

    obj_bytes = b"mock-compacted-leck-delta-payload"
    obj_sha = hashlib.sha256(obj_bytes).hexdigest()
    rec_key = hashlib.sha256(b"record-key-1").hexdigest()
    rec_json = json.dumps(
        {
            "format": 1,
            "module": "Conjectures.CITest.Demo",
            "key": rec_key,
            "object": obj_sha,
            "bytes": len(obj_bytes),
            "dependencies": [],
        }
    ).encode("utf-8")

    (src_store / "objects" / obj_sha).write_bytes(obj_bytes)
    (src_store / "records" / f"{rec_key}.leck").write_bytes(rec_json)

    bundle = export_module_leck_bundle(src_store, "Conjectures.CITest.Demo")
    assert bundle is not None

    # Clean install into a second worker's store
    dst_store = tmp_path / "leck-dst"
    assert install_leck_bundle(dst_store, bundle) is True
    assert (dst_store / "objects" / obj_sha).read_bytes() == obj_bytes
    assert (dst_store / "records" / f"{rec_key}.leck").read_bytes() == rec_json

    # Tampered object payload must be rejected before writing
    tampered_buf = io.BytesIO()
    with tarfile.open(fileobj=tampered_buf, mode="w:gz") as tf:
        for arcname, raw in ((f"records/{rec_key}.leck", rec_json), (f"objects/{obj_sha}", b"TAMPERED")):
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
    tampered_store = tmp_path / "leck-tampered"
    assert install_leck_bundle(tampered_store, tampered_buf.getvalue()) is False
    assert not (tampered_store / "objects" / obj_sha).exists()
    assert not (tampered_store / "records" / f"{rec_key}.leck").exists()


def test_leck_upload_grants_restricted_to_trusted_workers(tmp_path: Path) -> None:
    cfg = MasterConfig(
        public_url="http://127.0.0.1:8780",
        db_path=str(tmp_path / "master.sqlite"),
        logs_dir=str(tmp_path / "logs"),
        jwt_secret="test-secret",
    )
    cfg.cache.remote_sync = True
    store = MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
    storage = LocalStorage(tmp_path / "storage", cfg.public_url, cfg.jwt_secret)
    repo = ProofRepoManager(cfg.github_sync)
    rt = MasterRuntime(cfg=cfg, store=store, storage=storage, repo=repo)

    ck = "b" * 64
    artifacts = [
        ArtifactDescriptor(
            cache_key=ck,
            module="Conjectures.CITest.Demo",
            kind=ArtifactKind.OLEAN,
            size_bytes=1234,
            sha256="c" * 64,
        ),
        ArtifactDescriptor(
            cache_key=ck,
            module="Conjectures.CITest.Demo",
            kind=ArtifactKind.LECK_RECORD,
            size_bytes=567,
            sha256="d" * 64,
        ),
    ]

    job_row = {"kind": JobKind.VERIFY_PROOF.value}
    trusted_grants = rt.issue_upload_grants_for_result(
        job_row=job_row, verdict=Verdict.ACCEPTED, artifacts=artifacts, trust=TrustLevel.TRUSTED
    )
    assert {g.kind for g in trusted_grants} == {ArtifactKind.OLEAN, ArtifactKind.LECK_RECORD}
    assert all("artifacts/Conjectures/CITest/Demo/" in g.url for g in trusted_grants)

    untrusted_grants = rt.issue_upload_grants_for_result(
        job_row=job_row, verdict=Verdict.ACCEPTED, artifacts=artifacts, trust=TrustLevel.UNTRUSTED
    )
    assert [g.kind for g in untrusted_grants] == [ArtifactKind.OLEAN]


def test_local_side_by_side_leck_cache(tmp_path: Path) -> None:
    cache = SharedLocalCache(tmp_path / "worker-cache")
    ck = "9" * 64
    p_olean = cache.put_bytes(ArtifactKind.OLEAN, ck, b"olean-bytes")
    p_leck = cache.put_bytes(ArtifactKind.LECK_RECORD, ck, b"leck-bundle-bytes")
    assert p_olean.parent == p_leck.parent == cache.olean_dir
    assert p_olean.name == f"{ck}.olean"
    assert p_leck.name == f"{ck}.leck.tar.gz"
    # Live Leck records/ directory stays completely unpolluted
    assert list(cache.leck_records_dir.iterdir()) == []
