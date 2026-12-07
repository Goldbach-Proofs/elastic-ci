import base64
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

JENKINS_DIR = Path(__file__).resolve().parent
WORKER_DIR = JENKINS_DIR.parent.parent.parent / "worker/deploy/jenkins"
# Keep formal/deploy/jenkins ahead of worker/deploy/jenkins on sys.path!
for directory in (str(WORKER_DIR), str(JENKINS_DIR)):
    if directory in sys.path:
        sys.path.remove(directory)
    sys.path.insert(0, directory)

import elastic_pool
import elastic_pool_audit
import kproof_certificate as certificates
import verify_proof
from verify_proof import ProofCancelled, ProofRejected


def make_policy(**overrides):
    data = {
        "enabled": True,
        "dispatch_only": True,
        "confirm_rejections": True,
        "audit_percent": 100,
        "max_source_bytes": 1024 * 1024,
        "queue_timeout_seconds": 2,
        "queue_poll_seconds": 0.05,
        "max_queued_jobs": 2,
        "workers": {"worker-1": "pk1", "worker-2": "pk2"},
    }
    data.update(overrides)
    return data


def make_work_and_base(root):
    base = root / "proof-bases" / ("a" * 40 + "-stage-1")
    lean = base / "lean"
    (lean / ".lake/build/lib/lean/Goldbach").mkdir(parents=True)
    (lean / ".lake/build/bin").mkdir(parents=True)
    (lean / "Conjectures/Goldbach").mkdir(parents=True)
    (lean / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
    (lean / "lake-manifest.json").write_text("{}\n")
    (lean / "lakefile.toml").write_text('name = "goldbach"\n')
    (lean / ".lake/build/lib/lean/Goldbach/Base.olean").write_bytes(b"base")
    (lean / ".lake/build/bin/checklemma").write_bytes(b"checklemma-bin")
    (base / "PROOF_MERGE_REVISION").write_text("a" * 40 + "\n")
    (base / "CATALOGUE_REVISION").write_text("b" * 40 + "\n")

    toolchain = root / "toolchains/lean-4.36.0"
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin/lean").write_bytes(b"lean-bin")
    ownership = root / "controller/build-ownership.sh"
    ownership.parent.mkdir(parents=True)
    ownership.write_text("#!/bin/sh\n")

    work = root / "work"
    work.mkdir()
    (work / "task.kind").write_text("prove\n")
    (work / "pr.module").write_text("Conjectures.Goldbach.Demo\n")
    (work / "proof.lean").write_text("import Goldbach.Base\ntheorem demo : True := trivial\n")
    (work / "statement.txt").write_text("theorem demo : True\n")
    (work / "outside-build-order.txt").write_text("")
    (work / "base-imports.txt").write_text("Goldbach.Base\n")
    return base, lean, toolchain, ownership, work


class ElasticPoolDispatchOnlyTests(unittest.TestCase):
    def test_queued_lease_waits_for_worker_and_enforces_depth_timeout_and_cancel(self):
        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw)
            base = state / "base"
            base.mkdir()
            calls = {"n": 0}

            @contextmanager
            def fake_lease(b, allowed, exclude=()):
                calls["n"] += 1
                if calls["n"] < 3:
                    yield None
                else:
                    yield ("worker-2", 600)

            with mock.patch.object(elastic_pool, "STATE", state), \
                 mock.patch.object(elastic_pool, "lease", side_effect=fake_lease):
                with elastic_pool.queued_lease(base, {"worker-1": "k1", "worker-2": "k2"},
                                               timeout_seconds=5, poll_seconds=0.05, max_queued=2) as sel:
                    self.assertEqual(sel, ("worker-2", 600))
                self.assertEqual(calls["n"], 3)

            # Queue timeout raises ElasticPoolUnavailable
            @contextmanager
            def always_busy(b, allowed, exclude=()):
                yield None

            with mock.patch.object(elastic_pool, "STATE", state), \
                 mock.patch.object(elastic_pool, "lease", side_effect=always_busy):
                with self.assertRaises(elastic_pool.ElasticPoolUnavailable):
                    with elastic_pool.queued_lease(base, {"worker-1": "k1"},
                                                   timeout_seconds=0.1, poll_seconds=0.05, max_queued=2):
                        pass

            # Cancellation raises ProofCancelled immediately
            cancel = threading.Event()
            cancel.set()
            with mock.patch.object(elastic_pool, "STATE", state), \
                 mock.patch.object(elastic_pool, "lease", side_effect=always_busy):
                with self.assertRaises(ProofCancelled):
                    with elastic_pool.queued_lease(base, {"worker-1": "k1"},
                                                   timeout_seconds=5, poll_seconds=0.05,
                                                   max_queued=2, cancelled=cancel):
                        pass

            # Queue full raises ElasticPoolUnavailable immediately
            queue_dir = state / "queue"
            queue_dir.mkdir(exist_ok=True)
            with (queue_dir / "slot-0.lock").open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.object(elastic_pool, "STATE", state), \
                     mock.patch.object(elastic_pool, "lease", side_effect=always_busy):
                    with self.assertRaises(elastic_pool.ElasticPoolUnavailable):
                        with elastic_pool.queued_lease(base, {"worker-1": "k1"},
                                                       timeout_seconds=5, poll_seconds=0.05, max_queued=1):
                            pass

    def test_dispatch_only_allows_cold_cache_promotes_after_replay_and_stores_trusted_kproof(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, lean, toolchain, ownership, work = make_work_and_base(root)
            (work / "outside-build-order.txt").write_text("Conjectures.Goldbach.Dep\n")
            state = root / "state"
            state.mkdir()
            salt_file = root / "audit.salt"
            salt_file.write_bytes(b"s" * 32)
            trusted_pool = root / "trusted-kproofs"

            staged = [{"name": "a" * 64 + ".olean", "worker": "worker-1",
                       "size": 10, "sha256": "b" * 64, "etag": "e", "version_id": "v1"}]
            manifest = {"module": "Conjectures.Goldbach.Demo", "rests_on": [], "defs": []}

            @contextmanager
            def fake_queued_lease(b, allowed, **kwargs):
                yield ("worker-1", 600)

            def fake_run(node, budget, job, w, b, tc, own, current):
                # Cold cache plan has 0 objects, yet dispatch_only still runs on worker!
                att = "1" * 32
                return {
                    "job": str(job),
                    "attempt": att,
                    "request_sha256": "d" * 64,
                    "status": "accepted",
                    "worker": node,
                    "signature": "sig",
                    "certificate": base64.b64encode(b"verified-kproof-bytes").decode(),
                    "staged_artifacts": staged,
                }, att, "d" * 64

            promoted_calls = []

            with mock.patch.object(verify_proof, "grh_reached", return_value=False, create=True), \
                 mock.patch.object(elastic_pool, "STATE", state), \
                 mock.patch.object(elastic_pool, "policy", return_value=make_policy()), \
                 mock.patch.object(elastic_pool, "queued_lease", side_effect=fake_queued_lease), \
                 mock.patch.object(elastic_pool, "_run_on_worker", side_effect=fake_run), \
                 mock.patch.object(elastic_pool, "promote_worker_artifacts",
                                   side_effect=lambda items: promoted_calls.append(items)), \
                 mock.patch.object(certificates, "evaluate",
                                   return_value={"status": "verified", "manifest": manifest,
                                                 "audit": True, "seconds": 0.12}), \
                 mock.patch.dict(os.environ, {
                     "GOLDBACH_AUDIT_SALT_FILE": str(salt_file),
                     "GOLDBACH_TRUSTED_KPROOF_CACHE": str(trusted_pool),
                 }, clear=False):
                out = elastic_pool.verify(42, work, lean, toolchain, ownership)

            self.assertEqual(out, manifest)
            self.assertEqual(promoted_calls, [staged])
            # Trusted kproof saved under toolchain-bound content key
            saved = list(trusted_pool.glob("*.kproof"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].read_bytes(), b"verified-kproof-bytes")
            # Audit record captures producer worker for peer-worker auditing
            audits = list((state / "audits").glob("*.json"))
            self.assertEqual(len(audits), 1)
            audit_record = json.loads(audits[0].read_bytes())
            self.assertEqual(audit_record["worker"], "worker-1")

    def test_dispatch_only_confirms_rejection_on_independent_peer_and_never_falls_back(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, lean, toolchain, ownership, work = make_work_and_base(root)
            state = root / "state"
            state.mkdir()
            leased = []

            @contextmanager
            def fake_queued_lease(b, allowed, exclude=(), **kwargs):
                for node in ("worker-1", "worker-2"):
                    if node in allowed and node not in exclude:
                        leased.append((node, set(exclude)))
                        yield (node, 600)
                        return
                raise elastic_pool.ElasticPoolUnavailable("no peer")

            def fake_run(node, budget, job, w, b, tc, own, current):
                return {
                    "job": str(job),
                    "attempt": "att-1",
                    "request_sha256": "d" * 64,
                    "status": "rejected",
                    "reason": "REJECTED (memory): Lean compilation exceeded the 16 GiB memory limit",
                }, "att-1", "d" * 64

            with mock.patch.object(verify_proof, "grh_reached", return_value=False, create=True), \
                 mock.patch.object(elastic_pool, "STATE", state), \
                 mock.patch.object(elastic_pool, "policy", return_value=make_policy()), \
                 mock.patch.object(elastic_pool, "queued_lease", side_effect=fake_queued_lease), \
                 mock.patch.object(elastic_pool, "_run_on_worker", side_effect=fake_run):
                with self.assertRaises(ProofRejected) as ctx:
                    elastic_pool.verify(99, work, lean, toolchain, ownership)

            self.assertIn("16 GiB", str(ctx.exception))
            self.assertEqual(leased, [("worker-1", set()), ("worker-2", {"worker-1"})])

    def test_peer_worker_audit_excludes_producer_and_defers_when_no_peer_available(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, lean, toolchain, ownership, work = make_work_and_base(root)
            state = root / "state"
            state.mkdir()
            audits = state / "audits"
            audits.mkdir()
            salt_file = root / "audit.salt"
            salt_file.write_bytes(b"s" * 32)

            revision = (base / "PROOF_MERGE_REVISION").read_text().strip()
            catalogue = (base / "CATALOGUE_REVISION").read_text().strip()
            req_sha = "e" * 64
            attempt_id = "1" * 32
            ctx = certificates.expected(7, attempt_id, req_sha, work, base, revision, catalogue)
            manifest = {"module": "Conjectures.Goldbach.Demo", "rests_on": [], "defs": []}
            audit_file = audits / f"7-{req_sha}.json"
            body = {
                "job": 7,
                "worker": "worker-1",
                "context": ctx,
                "snapshot": base.name,
                "manifest": manifest,
                "files": {k: base64.b64encode((work / k).read_bytes()).decode() for k in certificates.PREPARED_FILES},
            }
            audit_file.write_bytes(certificates.encoded(body))

            seen_exclude = []

            @contextmanager
            def peer_lease(b, allowed, exclude=()):
                seen_exclude.append(set(exclude))
                yield ("worker-2", 600)

            peer_attempt = "2" * 32
            packed_bytes = certificates.encoded({"attempt": peer_attempt})
            packed_sha = hashlib.sha256(packed_bytes).hexdigest()
            peer_response = json.dumps({
                "job": "7",
                "attempt": peer_attempt,
                "request_sha256": packed_sha,
                "status": "accepted",
                "worker": "worker-2",
                "signature": "peer-sig",
                "certificate": base64.b64encode(b"peer-kproof").decode(),
            }).encode()

            def fake_capture(cmd, stdin_bytes, timeout, limit):
                if "pack.py" in " ".join(cmd):
                    return packed_bytes
                if "ssh" in cmd[0]:
                    return peer_response
                raise AssertionError(f"Unexpected cmd {cmd}")

            with mock.patch.object(elastic_pool_audit, "ROOT", root), \
                 mock.patch.object(elastic_pool_audit, "STATE", state), \
                 mock.patch.object(elastic_pool_audit, "read_state", side_effect=lambda p, maximum=0: json.loads(p.read_bytes())), \
                 mock.patch.object(elastic_pool_audit, "is_dispatch_only", return_value=True), \
                 mock.patch.object(elastic_pool_audit, "policy", return_value=make_policy()), \
                 mock.patch.object(elastic_pool_audit, "lease", side_effect=peer_lease), \
                 mock.patch.object(elastic_pool_audit, "cache_plan", return_value={"schema": 2, "objects": []}), \
                 mock.patch.object(elastic_pool_audit, "capture", side_effect=fake_capture), \
                 mock.patch.object(certificates, "evaluate",
                                   return_value={"status": "verified", "manifest": manifest, "audit": False, "seconds": 0.1}), \
                 mock.patch.object(elastic_pool_audit, "verify", side_effect=AssertionError("Must not compile on main CI")), \
                 mock.patch.dict(os.environ, {
                     "GOLDBACH_NODES_SSH_CONFIG": "/dev/null",
                     "GOLDBACH_AUDIT_SALT_FILE": str(salt_file),
                 }, clear=False):
                self.assertTrue(elastic_pool_audit.audit(audit_file))

            self.assertEqual(seen_exclude, [{"worker-1"}])

    def test_trusted_kproof_pool_resolves_controller_verified_kproof_without_local_deps_cache(self):
        import types
        from lean_dep_cache import kproof_content_key

        stub_kproof_sidecar = types.ModuleType("kproof_sidecar")
        stub_kproof_sidecar.KProofWorker = object
        with mock.patch.dict(sys.modules, {"kproof_sidecar": stub_kproof_sidecar}):
            import importlib
            import kproof_sidecar_service as sidecar
            importlib.reload(sidecar)

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, lean, toolchain, ownership, work = make_work_and_base(root)
            deps_cache = root / "empty-deps-cache"
            deps_cache.mkdir()
            trusted_cache = root / "trusted-kproofs"
            trusted_cache.mkdir()

            source = (work / "proof.lean").read_bytes()
            ckey = kproof_content_key(toolchain, "Conjectures.Goldbach.Demo", source)
            kproof_file = trusted_cache / f"{ckey}.kproof"
            kproof_file.write_bytes(b"trusted-kernel-cert")
            kproof_file.chmod(0o644)

            with mock.patch.object(sidecar, "DEPS_CACHE", deps_cache), \
                 mock.patch.object(sidecar, "TRUSTED_KPROOF_CACHE", trusted_cache), \
                 mock.patch.object(sidecar, "trusted_file", side_effect=lambda p, m: p):
                found = sidecar.resolve_trusted_kproof("missing-main-key", "missing-native-key", ckey)
            self.assertEqual(found, kproof_file)


if __name__ == "__main__":
    unittest.main()
