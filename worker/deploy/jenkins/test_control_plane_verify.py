"""Unit tests for worker/deploy/jenkins/control_plane_verify.py."""

import json
import os
import stat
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
        (self.base / "lean/.lake/build/lib/lean/Conjectures/Goldbach").mkdir(parents=True)
        (self.base / "lean/.lake/build/lib/lean/Conjectures/Goldbach/Existing.olean").write_bytes(b"olean")
        (self.base / "lean/lake-manifest.json").write_text(
            json.dumps({"packages": [{"name": "batteries"}, {"name": "mathlib"}]}) + "\n",
            encoding="utf-8",
        )
        (self.base / "verified-imports.json").write_text(
            json.dumps({
                "Conjectures.Goldbach.Existing": "old_sha",
                "Conjectures.Goldbach.Historical": "hist_sha",
            }) + "\n",
            encoding="utf-8",
        )
        (self.base / ".github/scripts").mkdir(parents=True)
        (self.base / ".github/scripts/outside-guard.mjs").write_text("// guard\n", encoding="utf-8")
        (self.base / "research").mkdir(parents=True)
        (self.base / "research/check-statement-scope.lean").write_text(
            "open Lean Elab Command\nelab \"#check_statement_scope \" t:term : command => pure ()\n",
            encoding="utf-8",
        )
        self.toolchain = self.root / "toolchain"
        self.toolchain.mkdir()
        self.ownership = self.root / "build-ownership.sh"
        self.ownership.write_text("#!/bin/sh\n", encoding="utf-8")

    def test_stage_overlaid_base_merges_verified_imports_and_preserves_base_inodes(self):
        overlay = self.root / "overlay"
        (overlay / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (overlay / "lean/Conjectures/Goldbach/Existing.lean").write_text("-- overlaid proof\n", encoding="utf-8")
        (overlay / "lean/Conjectures/Goldbach/NewDep.lean").write_text("-- new dep\n", encoding="utf-8")
        (overlay / "verified-imports.json").write_text(
            json.dumps({
                "Conjectures.Goldbach.Existing": "new_sha",
                "Conjectures.Goldbach.NewDep": "dep_sha",
            }) + "\n",
            encoding="utf-8",
        )

        staged = self.root / "staged"
        overlay_mods = cpv.stage_overlaid_base(self.base, overlay, staged)

        self.assertEqual(overlay_mods, {"Conjectures.Goldbach.Existing", "Conjectures.Goldbach.NewDep"})
        self.assertEqual((staged / "lean/Conjectures/Goldbach/Existing.lean").read_text(encoding="utf-8"), "-- overlaid proof\n")
        self.assertEqual((staged / "lean/Conjectures/Goldbach/NewDep.lean").read_text(encoding="utf-8"), "-- new dep\n")
        # Baseline verified-imports.json MUST be merged (Historical preserved!), never wiped!
        staged_idx = json.loads((staged / "verified-imports.json").read_text(encoding="utf-8"))
        self.assertEqual(staged_idx, {
            "Conjectures.Goldbach.Historical": "hist_sha",
            "Conjectures.Goldbach.Existing": "new_sha",
            "Conjectures.Goldbach.NewDep": "dep_sha",
        })
        # Underlying proof_base inodes MUST remain completely untouched!
        self.assertEqual((self.base / "lean/Conjectures/Goldbach/Existing.lean").read_text(encoding="utf-8"), "-- original base\n")
        base_idx = json.loads((self.base / "verified-imports.json").read_text(encoding="utf-8"))
        self.assertEqual(base_idx, {
            "Conjectures.Goldbach.Existing": "old_sha",
            "Conjectures.Goldbach.Historical": "hist_sha",
        })
        self.assertFalse((self.base / "lean/Conjectures/Goldbach/NewDep.lean").exists())

    def test_numeric_job_id_is_positive_and_deterministic(self):
        self.assertEqual(cpv.numeric_job_id("12345"), 12345)
        a = cpv.numeric_job_id("job_deadbeef01")
        b = cpv.numeric_job_id("job_deadbeef01")
        c = cpv.numeric_job_id("job_deadbeef02")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(10**14 <= a < 10**15)

    def test_validate_statement_syntax_blocks_lean_injection_and_allows_real_math(self):
        self.assertIsNone(cpv.validate_statement_syntax("∀ n d : Nat, 0 < d → (2*3)%d = 6%d"))
        self.assertIsNone(cpv.validate_statement_syntax("∃ x : Nat, x = 0 ∧ (x + 1 = 1 ↔ True)"))
        self.assertIsNone(cpv.validate_statement_syntax("∀ x : Nat, x.end = x.end"))

        for payload in (
            "True)\n#eval IO.println 1\nexample : Prop := (True",
            "True)\naxiom cheat : False\nexample : Prop := (True",
            "True) /- comment -/ (True",
            "True -- trailing comment",
            "True)\nelab \"x\" : command => pure ()\n(True",
            "True)\nset_option pp.all true\n(True",
            "∀ n : Nat, (n = n",
            "∀ n : Nat, n = n)",
            "\"string\"",
            "True\u202e",
        ):
            err = cpv.validate_statement_syntax(payload)
            self.assertIsNotNone(err, f"expected rejection for {payload!r}")

    def test_check_statement_rejects_uncompiled_overlay_imports_and_scopes_elab(self):
        overlay = self.root / "overlay"
        (overlay / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (overlay / "lean/Conjectures/Goldbach/FreshOverlay.lean").write_text("theorem x : True := trivial\n", encoding="utf-8")

        # 1) Uncompiled overlay-only import MUST be rejected before Docker
        res_overlay = cpv.check_statement(
            {"payload": {"statements": [{"id": "L-ov", "statement": "True", "imports": ["Conjectures.Goldbach.FreshOverlay"]}]}},
            proof_base=self.base,
            toolchain=self.toolchain,
            overlay_snapshot=overlay,
        )
        self.assertEqual(res_overlay["verdict"], "rejected")
        self.assertIn("incremental source overlay", res_overlay["diagnostic"])

        # 2) Non-existent .olean import MUST be rejected before Docker
        res_missing = cpv.check_statement(
            {"payload": {"statements": [{"id": "L-miss", "statement": "True", "imports": ["Conjectures.Goldbach.NoOlean"]}]}},
            proof_base=self.base,
            toolchain=self.toolchain,
        )
        self.assertEqual(res_missing["verdict"], "rejected")
        self.assertIn("no precompiled .olean", res_missing["diagnostic"])

        # 3) Statement injection MUST be rejected before Docker
        res_inj = cpv.check_statement(
            {"payload": {"statements": [{"id": "L-inj", "statement": "True)\n#eval 1\n(True"}]}},
            proof_base=self.base,
            toolchain=self.toolchain,
        )
        self.assertEqual(res_inj["verdict"], "rejected")
        self.assertIn("statement guard rejected", res_inj["diagnostic"])

        # 4) Valid statement with precompiled .olean mounts proof_base/lean :ro directly (NO cp -al, NO bash -lc)
        captured_lean = {}

        def fake_run(cmd, **_kwargs):
            self.assertEqual(cmd[0], "docker", "check_statement must not run cp -al")
            self.assertNotIn("bash", cmd)
            self.assertIn("/toolchain/bin/lean", cmd)
            self.assertIn("LEAN_SYSROOT=/toolchain", cmd)
            lean_path_arg = next(arg for arg in cmd if arg.startswith("LEAN_PATH="))
            self.assertEqual(
                lean_path_arg,
                "LEAN_PATH=/project/.lake/packages/mathlib/.lake/build/lib/lean:"
                "/project/.lake/packages/batteries/.lake/build/lib/lean:"
                "/project/.lake/build/lib/lean:/toolchain/lib/lean",
            )
            work_mount = next(arg for arg in cmd if arg.endswith(",target=/work,readonly"))
            work_dir = Path(work_mount.split("source=", 1)[1].split(",", 1)[0])
            captured_lean["src"] = (work_dir / "CheckStatement.lean").read_text(encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        job = {
            "payload": {
                "statements": [
                    {"id": "L-ok", "statement": "∀ n : Nat, n = n", "imports": ["Conjectures.Goldbach.Existing"]},
                ]
            }
        }
        with patch("control_plane_verify.subprocess.run", side_effect=fake_run):
            ok = cpv.check_statement(
                job,
                proof_base=self.base,
                toolchain=self.toolchain,
                sandbox_image="test-image:latest",
                docker_runtime="runc",
            )
        self.assertEqual(ok["verdict"], "accepted")
        self.assertIn("section GoldbachStatementScope", captured_lean["src"])
        self.assertIn("end GoldbachStatementScope", captured_lean["src"])
        self.assertIn("section GoldbachCheckedStmt0", captured_lean["src"])

    def test_verify_job_places_temp_workspace_under_work_root(self):
        custom_work_root = self.root / "same-fs-work"
        seen_paths = []

        def fake_verify(_entry_file, work, _project, _toolchain, _ownership):
            seen_paths.append(work.resolve())
            return {"ok": True}

        job = {
            "job_id": "job_workroot",
            "kind": "verify",
            "payload": {
                "task_id": "L-goldbach-wr",
                "module": "Conjectures.Goldbach.WR",
                "entry_file": "lean/Conjectures/Goldbach/WR.lean",
                "statement": "True",
                "imports": [],
            },
        }
        files = {"lean/Conjectures/Goldbach/WR.lean": "theorem wr : True := trivial\n"}
        res = cpv.verify_job(
            job,
            files,
            proof_base=self.base,
            toolchain=self.toolchain,
            ownership_check=self.ownership,
            work_root=custom_work_root,
            verify_fn=fake_verify,
            guard_fn=lambda *_a, **_kw: (True, "OK"),
            allow_verified_imports_fn=lambda *_a: None,
        )
        self.assertEqual(res["verdict"], "accepted")
        self.assertEqual(len(seen_paths), 1)
        self.assertTrue(str(seen_paths[0]).startswith(str(custom_work_root.resolve())))

    def test_stage_overlaid_base_inherits_leck_kernel_replay_generation(self):
        (self.base / ".kernel-replay-base").write_text("orig_owner " + ("a" * 64) + "\n", encoding="utf-8")
        overlay = self.root / "overlay"
        (overlay / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (overlay / "lean/Conjectures/Goldbach/NewDep.lean").write_text("theorem d : True := trivial\n", encoding="utf-8")

        fake_krc = types.ModuleType("kernel_replay_cache")
        inherited = []

        def fake_inherit(base, snapshot, final_path=None):
            inherited.append((base, snapshot))
            marker = snapshot / ".kernel-replay-base"
            marker.unlink(missing_ok=True)
            marker.write_text("staged_owner " + ("a" * 64) + "\n", encoding="utf-8")

        fake_krc.inherit_proof_generation = fake_inherit
        staged = self.root / "staged-gen"
        with patch.dict(sys.modules, {"kernel_replay_cache": fake_krc}):
            cpv.stage_overlaid_base(self.base, overlay, staged)

        self.assertEqual(len(inherited), 1)
        self.assertEqual((staged / ".kernel-replay-base").read_text(encoding="utf-8"), "staged_owner " + ("a" * 64) + "\n")
        self.assertEqual((self.base / ".kernel-replay-base").read_text(encoding="utf-8"), "orig_owner " + ("a" * 64) + "\n")

    def test_verify_job_single_file_stages_canonical_work_and_permissions(self):
        guard_calls = []

        def fake_guard(_base, work, *args, **_kwargs):
            guard_calls.append(args[0])
            self.assertEqual((work / "gap.id").read_text(encoding="utf-8").strip(), "L-goldbach-1")
            self.assertEqual((work / "pr.module").read_text(encoding="utf-8").strip(), "Conjectures.Goldbach.Demo")
            self.assertEqual((work / "task.kind").read_text(encoding="utf-8").strip(), "prove")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(work.stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((work / "proof.lean").stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((work / "source/Conjectures/Goldbach").stat().st_mode), 0o755)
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

    def test_verify_job_bypasses_elastic_routing_when_overlay_module_is_used(self):
        overlay = self.root / "overlay"
        (overlay / "lean/Conjectures/Goldbach").mkdir(parents=True)
        (overlay / "lean/Conjectures/Goldbach/FreshDep.lean").write_text("theorem d : True := trivial\n", encoding="utf-8")

        fake_routing = types.ModuleType("proof_routing")
        routed_jobs = []

        def fake_verify_prepared(entry_file, work, staged_base, toolchain, ownership, local_verify, *, job_id):
            routed_jobs.append(job_id)
            return local_verify(entry_file, work, staged_base / "lean", toolchain, ownership)

        fake_routing.verify_prepared = fake_verify_prepared

        def guard_with_outside_order(order_lines):
            def _guard(_base, work, *args, **_kwargs):
                if args[0] == "closure":
                    (work / "outside-build-order.txt").write_text("\n".join(order_lines) + "\n", encoding="utf-8")
                return True, "OK"
            return _guard

        base_job = {
            "job_id": "job_routed_42",
            "kind": "verify",
            "payload": {
                "task_id": "L-goldbach-42",
                "module": "Conjectures.Goldbach.Routed",
                "entry_file": "lean/Conjectures/Goldbach/Routed.lean",
                "statement": "True",
                "imports": ["Conjectures.Goldbach.Existing"],
            },
        }
        files = {"lean/Conjectures/Goldbach/Routed.lean": "theorem r : True := trivial\n"}

        # Case A: Does NOT reference FreshDep -> routes through proof_routing
        with patch.dict(sys.modules, {"proof_routing": fake_routing}):
            res_a = cpv.verify_job(
                base_job,
                files,
                proof_base=self.base,
                toolchain=self.toolchain,
                ownership_check=self.ownership,
                overlay_snapshot=overlay,
                use_elastic_routing=True,
                verify_fn=Mock(return_value={"routed": True}),
                guard_fn=guard_with_outside_order(["Conjectures.Goldbach.Existing"]),
                allow_verified_imports_fn=lambda *_a: None,
            )
        self.assertEqual(res_a["verdict"], "accepted")
        self.assertEqual(routed_jobs, [cpv.numeric_job_id("job_routed_42")])

        # Case B: Transitive dependency touches FreshDep in outside-build-order.txt -> bypasses elastic routing!
        routed_jobs.clear()
        with patch.dict(sys.modules, {"proof_routing": fake_routing}):
            res_b = cpv.verify_job(
                base_job,
                files,
                proof_base=self.base,
                toolchain=self.toolchain,
                ownership_check=self.ownership,
                overlay_snapshot=overlay,
                use_elastic_routing=True,
                verify_fn=Mock(return_value={"local_only": True}),
                guard_fn=guard_with_outside_order(["Conjectures.Goldbach.FreshDep"]),
                allow_verified_imports_fn=lambda *_a: None,
            )
        self.assertEqual(res_b["verdict"], "accepted")
        self.assertEqual(routed_jobs, [])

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


if __name__ == "__main__":
    unittest.main()
