import hashlib
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from lean_dep_cache import (
    compile_cached,
    dependency_keys,
    key,
    native_build_id,
    proof_base_revision,
    prune_community,
    store_cached,
)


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

    def test_native_build_id_ignores_proof_base_revision_and_tracks_toolchain_and_cpus(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            tc = root / "toolchain"
            (tc / "bin").mkdir(parents=True)
            (tc / "bin/lean").write_bytes(b"lean-binary-v1")
            base = root / "base"
            project = base / "lean"
            (project / "Conjectures/Goldbach").mkdir(parents=True)
            (project / ".lake/build/lib/lean/Lib").mkdir(parents=True)
            for name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml"):
                (project / name).write_text(f"{name}-v1\n")
            (project / ".lake/build/lib/lean/Lib/Base.olean").write_bytes(b"base-olean-v1")
            (project / "Conjectures/Goldbach/Dep.lean").write_text("import Lib.Base\n")
            work = root / "work"
            work.mkdir()
            (work / "base-imports.txt").write_text("Lib.Base\n")
            (work / "outside-build-order.txt").write_text("Conjectures.Goldbach.Dep\n")

            (base / "PROOF_MERGE_REVISION").write_text("1" * 40 + "\n")
            first = dependency_keys(base, work, native_build_id(tc, 8))
            (base / "PROOF_MERGE_REVISION").write_text("2" * 40 + "\n")
            second = dependency_keys(base, work, native_build_id(tc, 8))
            self.assertEqual(first, second)

            # Real base-import olean changes, cpu changes, and lean binary changes still invalidate.
            self.assertNotEqual(first, dependency_keys(base, work, native_build_id(tc, 4)))
            (project / ".lake/build/lib/lean/Lib/Base.olean").write_bytes(b"base-olean-v2")
            self.assertNotEqual(first, dependency_keys(base, work, native_build_id(tc, 8)))
            (project / ".lake/build/lib/lean/Lib/Base.olean").write_bytes(b"base-olean-v1")
            (tc / "bin/lean").write_bytes(b"lean-binary-v2")
            self.assertNotEqual(first, dependency_keys(base, work, native_build_id(tc, 8)))

    def test_prune_community_protects_active_keys_cleans_orphan_locks_and_trims_kproof_dir(self):
        with TemporaryDirectory() as temporary:
            cache = Path(temporary)
            active_key = "a" * 64
            evict_key = "b" * 64
            orphan_key = "c" * 64
            active = cache / f"{active_key}.olean"
            evictable = cache / f"{evict_key}.olean"
            orphan_lock = cache / f"{orphan_key}.lock"
            active.write_bytes(b"12345")
            evictable.write_bytes(b"12345")
            orphan_lock.write_bytes(b"")
            # Active key is intentionally older than evictable key.
            os.utime(active, (1, 1))
            os.utime(evictable, (100, 100))

            resident = cache / "kproof"
            resident.mkdir()
            old_kp = resident / ("d" * 64 + ".kproof")
            new_kp = resident / ("e" * 64 + ".kproof")
            old_kp.write_bytes(b"12345")
            new_kp.write_bytes(b"12345")
            os.utime(old_kp, (1, 1))
            os.utime(new_kp, (100, 100))

            self.assertTrue(prune_community(cache, limit=5, free_floor=0,
                                            protected=[active_key], kproof_limit=5))
            self.assertTrue(active.is_file())
            self.assertFalse(evictable.exists())
            self.assertFalse(orphan_lock.exists())
            self.assertFalse(old_kp.exists())
            self.assertTrue(new_kp.is_file())

    @unittest.skipUnless(os.name == "posix", "prime uses os.statvfs and POSIX file linking")
    def test_prime_touches_local_hits_protects_active_deps_and_skips_dep_kproofs(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            cache.mkdir()
            tc = root / "toolchain"
            (tc / "bin").mkdir(parents=True)
            lean_bytes = b"lean-bin"
            (tc / "bin/lean").write_bytes(lean_bytes)
            base = root / "base"
            project = base / "lean"
            (project / "Conjectures/Goldbach").mkdir(parents=True)
            (project / ".lake/build/lib/lean").mkdir(parents=True)
            for name in ("lean-toolchain", "lake-manifest.json", "lakefile.toml"):
                (project / name).write_text(f"{name}\n")
            (project / "Conjectures/Goldbach/Hit.lean").write_text("-- hit\n")
            (project / "Conjectures/Goldbach/Miss.lean").write_text("-- miss\n")
            work = root / "work"
            work.mkdir()
            (work / "base-imports.txt").write_text("")
            (work / "outside-build-order.txt").write_text(
                "Conjectures.Goldbach.Hit\nConjectures.Goldbach.Miss\n"
            )

            env = {
                "GOLDBACH_OSS_BUCKET": "test-bucket",
                "GOLDBACH_OSS_INTERNAL_ENDPOINT": "https://oss-cn-hangzhou-internal.aliyuncs.com",
            }
            with patch.dict(os.environ, env):
                import importlib
                import goldbach_cache_pool as pool
                importlib.reload(pool)

                image = "repo/img@sha256:" + "0" * 64
                main_keys = dependency_keys(base, work, pool.main_build_id(image, 6))
                native_keys = dependency_keys(base, work, native_build_id(tc, 8))

                hit_file = cache / (native_keys["Conjectures.Goldbach.Hit"] + ".olean")
                hit_file.write_bytes(b"cached-hit")
                os.utime(hit_file, (10, 10))
                stale_file = cache / ("f" * 64 + ".olean")
                stale_file.write_bytes(b"stale-entry-to-evict")
                os.utime(stale_file, (50, 50))

                miss_main = main_keys["Conjectures.Goldbach.Miss"]
                miss_bytes = b"remote-miss"
                miss_sha = hashlib.sha256(miss_bytes).hexdigest()
                kp_bytes = b"unused-dep-kproof"
                kp_sha = hashlib.sha256(kp_bytes).hexdigest()

                offer = {
                    "schema": 1,
                    "image": image,
                    "threads": 6,
                    "lean_sha256": hashlib.sha256(lean_bytes).hexdigest(),
                    "objects": [
                        {
                            "record": {
                                "name": f"{miss_main}.olean",
                                "size": len(miss_bytes),
                                "sha256": miss_sha,
                                "key": pool.object_key(f"{miss_main}.olean", miss_sha),
                            },
                            "grant": {"url": "https://unused"},
                        },
                        {
                            "record": {
                                "name": f"{miss_main}.kproof",
                                "size": len(kp_bytes),
                                "sha256": kp_sha,
                                "key": pool.object_key(f"{miss_main}.kproof", kp_sha),
                            },
                            "grant": {"url": "https://unused"},
                        },
                    ],
                }
                installed = []

                def fake_install(target, local_name, record, grant):
                    installed.append((target, local_name, record["name"]))
                    (target / local_name).write_bytes(miss_bytes)
                    return "remote"

                fake_statvfs = type("Vfs", (), {
                    "f_bavail": 10**9, "f_bfree": 10**9, "f_blocks": 10**9, "f_frsize": 4096,
                })()
                real_prune = pool.prune_community

                def tight_prune(path, *, protected=()):
                    return real_prune(path, limit=len(miss_bytes) + len(b"cached-hit"),
                                      free_floor=0, protected=protected)

                with (patch.object(pool, "install", side_effect=fake_install),
                      patch.object(pool.os, "statvfs", return_value=fake_statvfs),
                      patch.object(pool, "prune_community", side_effect=tight_prune)):
                    stats = pool.prime(cache, work, base, tc, 8, offer)

                self.assertEqual(stats, {"local": 1, "remote": 1, "miss": 0, "errors": 0})
                # Local hit had its mtime refreshed and was protected from eviction.
                self.assertGreater(hit_file.stat().st_mtime, 10)
                self.assertTrue(hit_file.is_file())
                self.assertTrue((cache / (native_keys["Conjectures.Goldbach.Miss"] + ".olean")).is_file())
                # Stale entry was evicted instead of active dependencies.
                self.assertFalse(stale_file.exists())
                # Dependency .kproof was NOT downloaded by prime().
                self.assertEqual([item[2] for item in installed], [f"{miss_main}.olean"])
                self.assertFalse((cache / "kproof").exists())
