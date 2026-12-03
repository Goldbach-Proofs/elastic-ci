import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from lean_dep_cache import compile_cached, key, proof_base_revision, prune_community, store_cached


class LeanDependencyCacheTests(unittest.TestCase):
    def test_live_proof_merge_revision_takes_precedence(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "REVISION").write_text("legacy\n")
            self.assertEqual(proof_base_revision(base).read_text(), "legacy\n")
            (base / "PROOF_MERGE_REVISION").write_text("merged\n")
            self.assertEqual(proof_base_revision(base).read_text(), "merged\n")

    def test_keys_follow_transitive_source_changes(self):
        base = "Conjectures.Goldbach.Base"
        middle = "Conjectures.Goldbach.Middle"
        root = "Conjectures.Goldbach.Root"
        state = b"frozen-toolchain-and-mathlib"

        def root_key(source):
            keys = {base: key(state, base, source, {})}
            keys[middle] = key(state, middle, f"import {base}\r\n".encode(), keys)
            return key(state, root, f"import {middle}\n".encode(), keys)

        self.assertNotEqual(root_key(b"original"), root_key(b"changed"))
        self.assertNotEqual(key(state, base, b"source", {}), key(b"new-toolchain", base, b"source", {}))

    @unittest.skipUnless(os.name == "posix", "the Jenkins cache uses Linux file locks")
    def test_second_job_reuses_only_the_complete_dependency_artifact(self):
        with TemporaryDirectory() as temporary:
            store = Path(temporary)
            first = store / "cold.olean"
            second = store / "warm.olean"
            compile_cached(store, "Conjectures.Goldbach.Test", "a" * 64, first,
                           lambda: first.write_bytes(b"compiled in the sandbox"))
            compile_again = Mock()
            compile_cached(store, "Conjectures.Goldbach.Test", "a" * 64, second, compile_again)
            compile_again.assert_not_called()
            self.assertEqual(first.read_bytes(), second.read_bytes())

    @unittest.skipUnless(os.name == "posix", "the Jenkins cache uses Linux file locks")
    def test_accepted_leaf_artifact_warms_downstream_dependency_lookup(self):
        with TemporaryDirectory() as temporary:
            store = Path(temporary)
            leaf = store / "leaf.olean"
            downstream = store / "downstream.olean"
            leaf.write_bytes(b"accepted submission olean")
            digest = key(b"ctx", "Conjectures.Goldbach.Leaf", b"import Mathlib\n", {})
            self.assertTrue(store_cached(store, "Conjectures.Goldbach.Leaf", digest, leaf))
            self.assertFalse(store_cached(store, "Conjectures.Goldbach.Leaf", digest, leaf))
            build = Mock()
            compile_cached(store, "Conjectures.Goldbach.Leaf", digest, downstream, build)
            build.assert_not_called()
            self.assertEqual(downstream.read_bytes(), b"accepted submission olean")

    def test_elastic_cache_evicts_oldest_olean_and_keeps_certificates(self):
        with TemporaryDirectory() as temporary:
            work = Path(temporary)
            cache = work / "cache"
            cache.mkdir()
            earlier = cache / ("a" * 64 + ".olean")
            later = cache / ("b" * 64 + ".olean")
            certificate = earlier.with_suffix(".kproof")
            for file in (earlier, later, certificate):
                file.write_bytes(b"test")
            os.utime(earlier, (1, 1))
            os.utime(later, (2, 2))
            build = Mock()
            compile_cached(cache, "Conjectures.Goldbach.Test", earlier.stem, work / "used.olean",
                           build, touch_hit=True)
            build.assert_not_called()
            self.assertTrue(prune_community(cache, limit=4, free_floor=0))
            self.assertTrue(earlier.is_file())
            self.assertFalse(later.exists())
            self.assertTrue(certificate.is_file())
