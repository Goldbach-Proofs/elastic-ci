import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from publish_proof_base import publish
from proof_base_oss_signer import LATEST, execute


class RecordedStorage:
    def __init__(self):
        self.objects = {}
        self.latest = None
        self.fail_source = False

    def get_latest(self, key):
        return self.latest

    def head_archive(self, key):
        return self.objects.get(key)

    def put_archive(self, key, path):
        if self.fail_source and "/source/" in key:
            raise OSError("upload failed")
        payload = path.read_bytes()
        result = {"key": key, "size": len(payload), "version_id": "v1",
                  "sha256": hashlib.sha256(payload).hexdigest()}
        self.objects[key] = result
        return result

    def put_latest(self, key, payload):
        self.latest = payload


class ProofBasePublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store, self.work = self.root / "store", self.root / "work"
        self.store.mkdir()
        self.work.mkdir()
        self.storage = RecordedStorage()
        self.base = self.store / "base-a"
        verifier = self.base / "lean/.lake/build/bin/checklemma"
        verifier.parent.mkdir(parents=True)
        verifier.write_bytes(b"trusted binary")
        for name in ("lean-toolchain", "lakefile.toml", "lake-manifest.json"):
            (self.base / "lean" / name).write_text(name)
        (self.base / "PROOF_MERGE_REVISION").write_text("a" * 40)
        (self.base / "CATALOGUE_REVISION").write_text("b" * 40)
        (self.base / ".kernel-replay-base").write_text("stable")
        (self.base / "verified-imports.json").write_text("{}")
        (self.store / "current").symlink_to(self.base)
        self.pack = self.enterContext(patch("publish_proof_base.make_archive", side_effect=self.pack_archive))

    def pack_archive(self, snapshot, path, runtime):
        path.write_text("runtime" if runtime else snapshot.revision)

    def advance(self):
        new = self.store / "base-b"
        from shutil import copytree
        copytree(self.base, new, copy_function=os.link)
        (new / "PROOF_MERGE_REVISION").unlink()
        (new / "PROOF_MERGE_REVISION").write_text("c" * 40)
        (self.store / "next").symlink_to(new)
        (self.store / "next").replace(self.store / "current")

    def publish(self):
        return publish(self.store, self.work, "proof-bases", self.storage)

    def test_merged_proof_changes_source_and_reuses_runtime(self):
        self.assertEqual(self.publish(), "published")
        old = self.storage.latest
        self.assertEqual(self.publish(), "unchanged")
        self.advance()
        self.assertEqual(self.publish(), "published")
        self.assertEqual(self.storage.latest["proof_merge_revision"], "c" * 40)

        self.assertEqual(self.storage.latest["objects"]["runtime"], old["objects"]["runtime"])
        self.assertNotEqual(self.storage.latest["source_id"], old["source_id"])
        self.assertEqual(self.pack.call_count, 3)

    def test_upload_failure_preserves_last_verified_latest(self):
        self.assertEqual(self.publish(), "published")
        old = self.storage.latest
        self.advance()
        self.storage.fail_source = True
        with self.assertRaisesRegex(OSError, "upload failed"):
            self.publish()
        self.assertIs(self.storage.latest, old)

    def test_runtime_with_new_inodes_reuses_identical_archive(self):
        self.assertEqual(self.publish(), "published")
        old = self.storage.latest
        self.advance()
        artifact = self.store / "base-b/lean/.lake/build/bin/checklemma"
        content = artifact.read_bytes()
        artifact.unlink()
        artifact.write_bytes(content)
        self.assertEqual(self.publish(), "published")
        self.assertEqual(self.storage.latest["objects"]["runtime"], old["objects"]["runtime"])
        self.assertEqual(self.storage.latest["runtime_id"], old["runtime_id"])
        self.assertNotEqual(self.storage.latest["runtime_fingerprint"], old["runtime_fingerprint"])
        self.assertEqual(self.publish(), "unchanged")

    def test_snapshot_that_advances_during_upload_retries_latest(self):
        def pack(snapshot, path, runtime):
            self.pack_archive(snapshot, path, runtime)
            if not runtime:
                self.advance()

        self.pack.side_effect = pack
        self.assertEqual(self.publish(), "superseded")
        self.assertIsNone(self.storage.latest)
        self.pack.side_effect = self.pack_archive
        self.assertEqual(self.publish(), "published")
        self.assertEqual(self.storage.latest["proof_merge_revision"], "c" * 40)


class SignerScopeTests(unittest.TestCase):
    def test_forced_signer_rejects_other_objects(self):
        public, internal = Mock(), Mock()
        for action in ("latest", "head", "sign", "publish"):
            with self.assertRaisesRegex(ValueError, "outside"):
                execute({"action": action, "key": "other/object"}, public, internal)
        self.assertEqual(public.mock_calls, [])
        self.assertEqual(internal.mock_calls, [])

    def test_signer_cannot_publish_manifest_for_unverified_archives(self):
        public, internal = Mock(), Mock()
        public.head_archive.return_value = None
        with self.assertRaisesRegex(ValueError, "unverified"):
            execute({"action": "publish", "key": LATEST, "manifest": {
                "schema": 1, "proof_merge_revision": "a" * 40, "catalogue_revision": "b" * 40,
                "runtime_id": "c" * 64, "source_id": "d" * 64, "objects": {"runtime": {"version_id": "v1"}},
            }}, public, internal)
        public.put_latest.assert_not_called()
