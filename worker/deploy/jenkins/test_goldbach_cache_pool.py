import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("GOLDBACH_OSS_BUCKET", "goldbach-test-bucket")
os.environ.setdefault("GOLDBACH_OSS_INTERNAL_ENDPOINT", "https://oss-internal.example")
os.environ.setdefault("GOLDBACH_OSS_PUBLIC_ENDPOINT", "https://oss-public.example")

import goldbach_cache_pool as pool
import goldbach_cache_pool_signer as signer_mod
from lean_dep_cache import dependency_keys, native_build_id


def write_base_and_work(root, proof_name="Conjectures.Goldbach.Target"):
    base = root / "base"
    lean = base / "lean"
    (lean / ".lake/build/lib/lean/Goldbach").mkdir(parents=True)
    (lean / "Conjectures/Goldbach").mkdir(parents=True)
    (lean / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n")
    (lean / "lake-manifest.json").write_text("{}\n")
    (lean / "lakefile.toml").write_text('name = "goldbach"\n')
    (lean / ".lake/build/lib/lean/Goldbach/Base.olean").write_bytes(b"base-olean")
    (lean / "Conjectures/Goldbach/Dep.lean").write_text("import Goldbach.Base\ndef dep := 1\n")
    (base / "PROOF_MERGE_REVISION").write_text("a" * 40 + "\n")

    toolchain = root / "toolchain"
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin/lean").write_bytes(b"fake-lean-binary")

    work = root / "work"
    work.mkdir()
    (work / "base-imports.txt").write_text("Goldbach.Base\n")
    (work / "outside-build-order.txt").write_text("Conjectures.Goldbach.Dep\n")
    (work / "pr.module").write_text(proof_name + "\n")
    (work / "proof.lean").write_text("import Conjectures.Goldbach.Dep\ntheorem t : True := trivial\n")
    return base, toolchain, work


class FakeOss:
    def __init__(self):
        self.objects = {}
        self.copies = []
        self.sdk = SimpleNamespace(
            HeadObjectRequest=lambda **kw: SimpleNamespace(**kw),
            PutObjectRequest=lambda **kw: SimpleNamespace(**kw),
            GetObjectRequest=lambda **kw: SimpleNamespace(**kw),
            CopyObjectRequest=lambda **kw: SimpleNamespace(**kw),
        )
        self.client = self

    def read_object(self, fn, req):
        return fn(req)

    def head_object(self, req):
        obj = self.objects.get(req.key)
        if obj is None:
            return None
        if getattr(req, "version_id", None) and obj["version"] != req.version_id:
            return None
        return SimpleNamespace(
            content_length=len(obj["body"]),
            version_id=obj["version"],
            metadata=dict(obj["metadata"]),
        )

    def copy_object(self, req):
        src = self.objects[req.source_key]
        self.objects[req.key] = {
            "body": src["body"],
            "version": "promoted-v1",
            "metadata": dict(req.metadata),
        }
        self.copies.append((req.source_key, req.key, dict(req.metadata)))
        return SimpleNamespace(version_id="promoted-v1")

    def presign(self, req, expires=None):
        headers = {}
        for k, v in (getattr(req, "metadata", None) or {}).items():
            headers[f"x-oss-meta-{k}"] = v
        return SimpleNamespace(
            url=f"https://oss.example/{req.key}",
            signed_headers=headers,
        )


class GoldbachCachePoolP3Tests(unittest.TestCase):
    def test_worker_signer_role_is_restricted_to_staging_prefix_and_worker_id(self):
        oss = FakeOss()
        name = "a" * 64 + ".olean"
        sha = "b" * 64
        md5 = base64.b64encode(b"0123456789abcdef").decode()
        staged_key = pool.staging_object_key("worker-2", name, sha)
        record = {"worker": "worker-2", "name": name, "size": 128, "sha256": sha, "key": staged_key}

        with mock.patch.dict(os.environ, {
            "GOLDBACH_SIGNER_ROLE": "worker",
            "GOLDBACH_SIGNER_WORKER": "worker-2",
        }, clear=False):
            grant = signer_mod.execute({
                "action": "worker-cache-put",
                "key": staged_key,
                "record": record,
                "md5": md5,
            }, oss, oss)
            self.assertIn(staged_key, grant["url"])
            self.assertEqual(grant["headers"]["x-oss-meta-worker"], "worker-2")
            self.assertEqual(grant["headers"]["x-oss-meta-sha256"], sha)

            # Denied: forging another worker's staging path
            other_key = pool.staging_object_key("worker-3", name, sha)
            with self.assertRaises(ValueError):
                signer_mod.execute({
                    "action": "worker-cache-put",
                    "key": other_key,
                    "record": {"worker": "worker-3", "name": name, "size": 128, "sha256": sha, "key": other_key},
                    "md5": md5,
                }, oss, oss)

            # Denied: writing to trusted cache, promoting, or getting batch
            trusted_key = pool.object_key(name, sha)
            trusted_rec = {"name": name, "size": 128, "sha256": sha, "key": trusted_key}
            for forbidden in ("cache-put", "cache-promote", "cache-get", "cache-get-batch"):
                with self.assertRaises(ValueError):
                    signer_mod.execute({"action": forbidden, "key": trusted_key, "record": trusted_rec}, oss, oss)

    def test_controller_cache_promote_verifies_staged_metadata_and_copies_to_trusted_prefix(self):
        oss = FakeOss()
        name = "c" * 64 + ".olean"
        body = b"compiled-olean-bytes"
        sha = hashlib.sha256(body).hexdigest()
        staged_key = pool.staging_object_key("worker-1", name, sha)
        trusted_key = pool.object_key(name, sha)
        oss.objects[staged_key] = {
            "body": body,
            "version": "stage-v1",
            "metadata": {"sha256": sha, "worker": "worker-1"},
        }
        source_record = {"worker": "worker-1", "name": name, "size": len(body),
                         "sha256": sha, "key": staged_key, "version": "stage-v1"}
        target_record = {"name": name, "size": len(body), "sha256": sha, "key": trusted_key}

        with mock.patch.dict(os.environ, {"GOLDBACH_SIGNER_ROLE": "controller"}, clear=False):
            promoted = signer_mod.execute({
                "action": "cache-promote",
                "key": trusted_key,
                "source_record": source_record,
                "record": target_record,
            }, oss, oss)
            self.assertEqual(promoted, {"version": "promoted-v1", "promoted": True})
            self.assertEqual(len(oss.copies), 1)
            self.assertEqual(oss.copies[0][0], staged_key)
            self.assertEqual(oss.copies[0][1], trusted_key)

            # Tampered sha256 or mismatched version_id on a fresh key must be rejected
            bad_name = "d" * 64 + ".olean"
            bad_staged = pool.staging_object_key("worker-1", bad_name, sha)
            bad_trusted = pool.object_key(bad_name, sha)
            oss.objects[bad_staged] = {
                "body": body,
                "version": "stage-v2",
                "metadata": {"sha256": sha, "worker": "worker-1"},
            }
            with self.assertRaises(ValueError):
                signer_mod.execute({
                    "action": "cache-promote",
                    "key": bad_trusted,
                    "source_record": {"worker": "worker-1", "name": bad_name, "size": len(body),
                                      "sha256": sha, "key": bad_staged, "version": "wrong-version"},
                    "record": {"name": bad_name, "size": len(body), "sha256": sha, "key": bad_trusted},
                }, oss, oss)

    def test_stage_upload_promote_staged_and_schema2_plan_native_roundtrip(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            base, toolchain, work = write_base_and_work(root)
            dep_keys = dependency_keys(base, work, native_build_id(toolchain, 8))
            dep_key = dep_keys["Conjectures.Goldbach.Dep"]
            olean_name = f"{dep_key}.olean"
            olean_bytes = b"worker-built-native-olean"
            olean_sha = hashlib.sha256(olean_bytes).hexdigest()

            worker_cache = root / "worker-cache"
            worker_cache.mkdir()
            (worker_cache / olean_name).write_bytes(olean_bytes)

            staged_store = {}
            trusted_store = {}

            class FakeSigner:
                def request(self, action, key, **params):
                    if action == "worker-cache-put":
                        return {"url": f"https://stage/{params['record']['key']}", "headers": {}}
                    if action == "worker-cache-head":
                        k = params["record"]["key"]
                        return {"version": "sv-1"} if k in staged_store else {}
                    if action == "cache-promote":
                        src = params["source_record"]
                        dst = params["record"]
                        body = staged_store[src["key"]]
                        assert hashlib.sha256(body).hexdigest() == dst["sha256"]
                        trusted_store[dst["key"]] = body
                        return {"version": "tv-1", "promoted": True}
                    if action == "cache-get-batch":
                        return [{"url": f"https://trusted/{r['key']}", "headers": {}} for r in params["records"]]
                    raise AssertionError(f"Unexpected action {action}")

            signer = FakeSigner()

            def fake_transfer(method, path, record, grant, *, seconds=0, staging=False):
                if method == "PUT":
                    staged_store[record["key"]] = Path(path).read_bytes()
                elif method == "GET":
                    Path(path).write_bytes(trusted_store[record["key"]])
                else:
                    raise AssertionError(f"Unexpected method {method}")

            with mock.patch.object(pool, "transfer", side_effect=fake_transfer):
                staged = pool.stage_upload(worker_cache, signer, "worker-1", [olean_name])

            self.assertEqual(len(staged), 1)
            self.assertEqual(staged[0]["name"], olean_name)
            self.assertEqual(staged[0]["sha256"], olean_sha)
            self.assertEqual(staged[0]["version"], "sv-1")

            # Controller promotes staged record after verified kernel replay
            mirror_state = root / "mirror-state"
            mirror_state.mkdir()
            stats = pool.promote_staged(mirror_state, signer, staged)
            self.assertEqual(stats, {"promoted": 1, "errors": 0})
            self.assertIn(pool.object_key(olean_name, olean_sha), trusted_store)

            # Next job on worker-2 gets schema=2 native plan directly from native_artifacts!
            offer = pool.plan_native(mirror_state, signer, base, work, toolchain, cpus=8)
            self.assertEqual(offer["schema"], 2)
            self.assertEqual(len(offer["objects"]), 1)
            self.assertEqual(offer["objects"][0]["record"]["name"], olean_name)

            # Worker-2 primes its local cache directly from the schema=2 offer
            worker2_cache = root / "worker2-cache"
            worker2_cache.mkdir()

            with mock.patch.object(pool, "transfer", side_effect=fake_transfer), \
                 mock.patch.object(pool, "prune_community", return_value=True), \
                 mock.patch("os.statvfs", return_value=SimpleNamespace(f_bavail=10**8, f_frsize=4096)):
                prime_stats = pool.prime(worker2_cache, work, base, toolchain, 8, offer)

            self.assertEqual(prime_stats["remote"], 1)
            self.assertEqual(prime_stats["errors"], 0)
            self.assertEqual((worker2_cache / olean_name).read_bytes(), olean_bytes)


if __name__ == "__main__":
    unittest.main()
