"""Unit tests for worker/deploy/jenkins/control_plane_verify.py."""

import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import control_plane_verify as cpv


class FakeProofRejected(ValueError):
    pass


class ControlPlaneVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base = self.root / "base"
        (self.base / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (self.base / "lean/Conjectures/Goldbach/Existing.lean").write_text("-- original base\n", encoding="utf-8")
        (self.base / "verified-imports.json").write_text('{"Conjectures.Goldbach.Existing": "old"}\n', encoding="utf-8")
        (self.base / ".github/scripts").mkdir(parents=True)
        (self.base / ".github/scripts/outside-guard.mjs").write_text("// guard\n", encoding="utf-8")
        (self.base / "research").mkdir(parents=True)
        (self.base / "research/check-statement-scope.lean").write_text("-- scope\n", encoding="utf-8")
        self.toolchain = self.root / "toolchain"
        self.toolchain.mkdir()
        self.ownership = self.root / "build-ownership.sh"
        self.ownership.write_text("#!/bin/sh\n", encoding="utf-8")

    def test_stage_overlaid_base_never_mutates_proof_base_inodes(self):
        overlay = self.root / "overlay"
        (overlay / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (overlay / "lean/Conjectures/Goldbach/Existing.lean").write_text("-- overlaid proof\n", encoding="utf-8")
        (overlay / "lean/Conjectures/Goldbach/NewDep.lean").write_text("-- new dep\n", encoding="utf-8")
        (overlay / "verified-imports.json").write_text('{"Conjectures.Goldbach.Existing": "new"}\n', encoding="utf-8")

        staged = self.root / "staged"
        cpv.stage_overlaid_base(self.base, overlay, staged)

        self.assertEqual((staged / "lean/Conjectures/Goldbach/Existing.lean").read_text(encoding="utf-8"), "-- overlaid proof\n")
        self.assertEqual((staged / "lean/Conjectures/Goldbach/NewDep.lean").read_text(encoding="utf-8"), "-- new dep\n")
        self.assertEqual((self.base / "lean/Conjectures/Goldbach/Existing.lean").read_text(encoding="utf-8"), "-- original base\n")
        self.assertEqual((self.base / "verified-imports.json").read_text(encoding="utf-8"), '{"Conjectures.Goldbach.Existing": "old"}\n')
        self.assertFalse((self.base / "lean/Conjectures/Goldbach/NewDep.lean").exists())

    def test_numeric_job_id_is_positive_and_deterministic(self):
        self.assertEqual(cpv.numeric_job_id("12345"), 12345)
        a = cpv.numeric_job_id("job_deadbeef01")
        b = cpv.numeric_job_id("job_deadbeef01")
        c = cpv.numeric_job_id("job_deadbeef02")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(10**14 <= a < 10**15)

    def test_verify_job_single_file_stages_canonical_work_and_calls_verify(self):
        guard_calls = []

        def fake_guard(_base, work, *args, **_kwargs):
            guard_calls.append(args[0])
            self.assertEqual((work / "gap.id").read_text(encoding="utf-8").strip(), "L-goldbach-1")
            self.assertEqual((work / "pr.module").read_text(encoding="utf-8").strip(), "Conjectures.Goldbach.Demo")
            self.assertEqual((work / "task.kind").read_text(encoding="utf-8").strip(), "prove")
            return True, "OK"

        allow_calls = []
        verify_calls = []

        def fake_verify(entry_file, work, project, toolchain, ownership):
            verify_calls.append((entry_file, work, project, toolchain, ownership))
            return {"rests_on": [{"module": "Conjectures.Goldbach.Demo", "sha256": "a" * 64}], "defs": []}

        job = {
            "job_id": "job_001",
            "kind": "verify",
            "payload": {
                "task_id": "L-goldbach-1",
                "module": "Conjectures.Goldbach.Demo",
                "entry_file": "lean/Conjectures/Goldbach/Demo.lean",
                "statement": "True",
                "kind": "prove",
                "imports": ["Conjectures.Goldbach.Existing"],
            },
        }
        files = {"lean/Conjectures/Goldbach/Demo.lean": "theorem demo : True := trivial\n"}

        res = cpv.verify_job(
            job,
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            verify_fn=fake_verify,
            guard_fn=fake_guard,
            allow_verified_imports_fn=lambda b, w: allow_calls.append((b, w)),
        )
        self.assertEqual(res["verdict"], "accepted")
        self.assertEqual(guard_calls, ["gap-of-file", "imports", "closure"])
        self.assertEqual(len(allow_calls), 1)
        self.assertEqual(len(verify_calls), 1)
        self.assertEqual(verify_calls[0][0], "lean/Conjectures/Goldbach/Demo.lean")

    def test_verify_job_maps_proof_rejected_and_propagates_cut_children(self):
        job = {
            "job_id": "job_002",
            "kind": "verify",
            "payload": {
                "task_id": "L-goldbach-2",
                "module": "Conjectures.Goldbach.CutDemo",
                "entry_file": "lean/Conjectures/Goldbach/CutDemo.lean",
                "statement": "True",
                "kind": "cut",
                "imports": [],
            },
        }
        files = {"lean/Conjectures/Goldbach/CutDemo.lean": "theorem demo : True := trivial\n"}

        rejected = cpv.verify_job(
            job,
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            verify_fn=Mock(side_effect=FakeProofRejected("REJECTED (sorry): found sorry")),
            guard_fn=lambda *_a, **_kw: (True, "OK"),
            allow_verified_imports_fn=lambda *_a: None,
        )
        self.assertEqual(rejected["verdict"], "rejected")
        self.assertIn("sorry", rejected["diagnostic"])

        accepted = cpv.verify_job(
            job,
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            verify_fn=Mock(return_value={"children": ["P1", "P2"]}),
            guard_fn=lambda *_a, **_kw: (True, "OK"),
            allow_verified_imports_fn=lambda *_a: None,
        )
        self.assertEqual(accepted["verdict"], "accepted")
        self.assertEqual(accepted["children"], ["P1", "P2"])

    def test_verify_job_assembly_and_multifile_use_expected_guard_commands(self):
        seen = []

        def fake_guard(_base, _work, *args, **_kwargs):
            seen.append(args[0])
            return True, "OK"

        job = {
            "job_id": "job_003",
            "kind": "assembly",
            "payload": {
                "parent_id": "L-parent",
                "module": "Conjectures.Cuts.Assembly01",
                "entry_file": "lean/Conjectures/Cuts/Assembly01.lean",
                "statement": "True",
                "imports": ["Conjectures.Goldbach.Existing"],
            },
        }
        files = {
            "lean/Conjectures/Cuts/Assembly01.lean": "theorem a : True := trivial\n",
            "lean/Conjectures/Cuts/Helper.lean": "def h := 1\n",
        }
        res = cpv.verify_assembly(
            job,
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            verify_fn=Mock(return_value={"ok": True}),
            guard_fn=fake_guard,
        )
        self.assertEqual(res["verdict"], "accepted")
        self.assertEqual(seen, ["assembly-closure"])

        seen.clear()
        res_multi = cpv.verify_job(
            {**job, "kind": "verify"},
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            verify_fn=Mock(return_value={"ok": True}),
            guard_fn=fake_guard,
        )
        self.assertEqual(res_multi["verdict"], "accepted")
        self.assertEqual(seen, ["gap-of-file", "bundle-closure"])

    def test_verify_job_can_route_through_proof_routing(self):
        fake_routing = types.ModuleType("proof_routing")
        called = {}

        def fake_verify_prepared(entry_file, work, staged_base, toolchain, ownership, local_verify, *, job_id):
            called["entry_file"] = entry_file
            called["job_id"] = job_id
            return local_verify(entry_file, work, staged_base / "lean", toolchain, ownership)

        fake_routing.verify_prepared = fake_verify_prepared
        job = {
            "job_id": "job_routed_42",
            "kind": "verify",
            "payload": {
                "task_id": "L-goldbach-42",
                "module": "Conjectures.Goldbach.Routed",
                "entry_file": "lean/Conjectures/Goldbach/Routed.lean",
                "statement": "True",
                "imports": [],
            },
        }
        files = {"lean/Conjectures/Goldbach/Routed.lean": "theorem r : True := trivial\n"}
        with patch.dict(sys.modules, {"proof_routing": fake_routing}):
            res = cpv.verify_job(
                job,
                files,
                proof_base=self.base,
                toolchain=self.toolchain,
                ownership_check=self.ownership,
                use_elastic_routing=True,
                verify_fn=Mock(return_value={"routed": True}),
                guard_fn=lambda *_a, **_kw: (True, "OK"),
                allow_verified_imports_fn=lambda *_a: None,
            )
        self.assertEqual(res["verdict"], "accepted")
        self.assertEqual(called["job_id"], cpv.numeric_job_id("job_routed_42"))

    def test_check_statement_validates_imports_and_invokes_sandbox(self):
        bad = cpv.check_statement(
            {"payload": {"statements": [{"id": "L-bad", "statement": "True", "imports": ["Mathlib; #eval 1"]}]}},
            proof_base=self.base,
            toolchain=self.toolchain,
        )
        self.assertEqual(bad["verdict"], "rejected")
        self.assertIn("invalid import", bad["diagnostic"])

        job = {
            "payload": {
                "statements": [
                    {"id": "L-ok", "statement": "∀ n : Nat, n = n", "imports": ["Conjectures.Goldbach.Existing"]},
                ]
            }
        }
        with patch("control_plane_verify.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            ok = cpv.check_statement(
                job,
                proof_base=self.base,
                toolchain=self.toolchain,
                sandbox_image="test-image:latest",
                docker_runtime="runc",
            )
        self.assertEqual(ok["verdict"], "accepted")
        cmd = run.call_args.args[0]
        self.assertIn("--network", cmd)
        self.assertIn("none", cmd)
        self.assertIn("--read-only", cmd)
        self.assertIn("test-image:latest", cmd)


if __name__ == "__main__":
    unittest.main()
