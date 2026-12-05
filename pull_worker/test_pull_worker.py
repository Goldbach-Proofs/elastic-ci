"""Unit tests for pull_worker (hardlink isolation, overlay SHA-256 verification, LeckEngine fail-closed)."""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from pull_worker.engines import LeckEngine, MockEngine, copy_isolated_file, stage_overlaid_base
from pull_worker.runner import WorkerDaemon


class PullWorkerTests(unittest.TestCase):
    def test_stage_overlaid_base_never_mutates_proof_base_inodes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "proof_base"
            overlay = root / "overlay"
            staged = root / "staged"

            orig_file = base / "lean" / "Conjectures" / "Goldbach" / "Demo.lean"
            orig_file.parent.mkdir(parents=True)
            orig_file.write_bytes(b"theorem demo : True := trivial\n")
            orig_ino = orig_file.stat().st_ino

            ov_file = overlay / "lean" / "Conjectures" / "Goldbach" / "Demo.lean"
            ov_file.parent.mkdir(parents=True)
            ov_file.write_bytes(b"-- overlaid version\ntheorem demo : True := trivial\n")

            stage_overlaid_base(base, overlay, staged)

            staged_file = staged / "lean" / "Conjectures" / "Goldbach" / "Demo.lean"
            self.assertIn(b"-- overlaid version", staged_file.read_bytes())
            self.assertEqual(orig_file.read_bytes(), b"theorem demo : True := trivial\n")
            self.assertEqual(orig_file.stat().st_ino, orig_ino)
            if os.name == "posix":
                self.assertNotEqual(staged_file.stat().st_ino, orig_ino)

    def test_leck_engine_fails_closed_when_outside_guard_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            base = root / "empty_base"
            base.mkdir()
            engine = LeckEngine(
                proof_base=base,
                toolchain=root / "tc",
                controller_dir=root / "ctrl",
                ownership_check=root / "own.sh",
            )
            res = engine.run_verify(
                {"payload": {"task_id": "L-goldbach-1", "entry_file": "lean/Conjectures/Goldbach/A.lean", "module": "Conjectures.Goldbach.A", "kind": "prove", "statement": "True"}},
                {"lean/Conjectures/Goldbach/A.lean": "theorem a : True := trivial\n"},
                lambda: root / "ov",
            )
            self.assertEqual(res["verdict"], "error")
            self.assertIn("outside-guard.mjs", res["diagnostic"])

    def test_mock_engine_rejects_trivial_cheat_on_concrete_statement(self) -> None:
        engine = MockEngine()
        res = engine.run_verify(
            {"payload": {"task_id": "L-goldbach-1", "entry_file": "lean/Conjectures/Goldbach/A.lean", "kind": "prove", "statement": "∀ n : Nat, n + 0 = n"}},
            {"lean/Conjectures/Goldbach/A.lean": "theorem cheat : True := trivial\n"},
            lambda: Path("."),
        )
        self.assertEqual(res["verdict"], "rejected")

    def test_overlay_sync_rejects_corrupt_sha256_without_advancing_known_sha(self) -> None:
        class FakeClient:
            def __init__(self, payload: bytes, expected_sha: str):
                self.payload = payload
                self.expected_sha = expected_sha

            def call(self, method: str, path: str, *, body=None, params=None, extra_headers=None):
                if path == "/api/v1/worker/proofs/file":
                    return self.payload, {"X-Goldbach-File": "lean/Conjectures/Goldbach/Demo.lean"}
                return {
                    "up_to_date": False,
                    "sha256": "a" * 64,
                    "modules": {"Conjectures.Goldbach.Demo": self.expected_sha},
                }

        with tempfile.TemporaryDirectory() as td:
            good_bytes = b"theorem demo : True := trivial\n"
            good_sha = hashlib.sha256(good_bytes).hexdigest()

            bad_daemon = WorkerDaemon(
                client=FakeClient(b"TAMPERED", good_sha),  # type: ignore[arg-type]
                engine=MockEngine(),
                worker_id="w1",
                capabilities=["standard"],
                slots=1,
                overlay_dir=Path(td) / "ov",
            )
            bad_snap = bad_daemon.sync_proof_overlay()
            self.assertEqual(bad_daemon._known_verified_sha, "")
            self.assertFalse((bad_snap / "lean" / "Conjectures" / "Goldbach" / "Demo.lean").exists())

            # Now succeed with matching bytes
            bad_daemon.client = FakeClient(good_bytes, good_sha)  # type: ignore[assignment]
            snap = bad_daemon.sync_proof_overlay()
            self.assertTrue((snap / "lean" / "Conjectures" / "Goldbach" / "Demo.lean").is_file())
            self.assertEqual(bad_daemon._known_verified_sha, "a" * 64)


if __name__ == "__main__":
    unittest.main()
