import base64
import fcntl
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from elastic_native import NativeOutOfMemory, distinct_core_cpus
from overflow_worker import PREPARED_FILES, dispatch, encoded, handle
from verify_proof import ProofRejected, verify as verify_source


class OverflowWorkerTests(unittest.TestCase):
    def test_core_binding_respects_the_parent_affinity(self):
        topology = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for cpu, siblings in ((1, "0-1"), (4, "4-5"), (5, "4-5")):
            path = topology / f"cpu{cpu}/topology"
            path.mkdir(parents=True)
            (path / "thread_siblings_list").write_text(siblings)
        with patch("elastic_native.CPU_TOPOLOGY", topology):
            self.assertEqual(distinct_core_cpus({5, 4, 1}), (1, 4))

    def test_occupied_instance_does_not_start_second_execution(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        lock_path = root / "worker.lock"
        payload = encoded({"job": "124", "attempt": "b" * 32,
                           "files": {name: "" for name in PREPARED_FILES}})
        with lock_path.open("a") as occupied, patch("overflow_worker.verify_proof.verify") as verify:
            fcntl.flock(occupied, fcntl.LOCK_EX | fcntl.LOCK_NB)
            receipt = handle(payload, root, root, root, lock_path)
        self.assertEqual(receipt["status"], "busy")
        verify.assert_not_called()

    def test_receipt_is_bound_to_the_exact_request(self):
        request = encoded({"job": "123", "attempt": "a" * 32})
        receipt = {
            "job": "123", "attempt": "a" * 32, "status": "accepted",
            "request_sha256": hashlib.sha256(request).hexdigest(), "manifest": {},
        }
        with patch("overflow_worker.subprocess.run") as run:
            run.return_value.stdout = encoded(receipt)
            self.assertEqual(dispatch(["ssh", "worker"], request, 5), receipt)
            run.return_value.stdout = encoded({**receipt, "attempt": "b" * 32})
            with self.assertRaisesRegex(ValueError, "does not match"):
                dispatch(["ssh", "worker"], request, 5)

    def test_worker_uses_configured_resources_and_phase_limits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = dict.fromkeys(PREPARED_FILES, b"")
        files.update({"proof.lean": b"example : True := trivial\n",
                      "pr.module": b"Conjectures.Goldbach.Test", "task.kind": b"prove"})
        payload = encoded({"job": "125", "attempt": "c" * 32, "baseline": "matching",
                           "files": {name: base64.b64encode(data).decode() for name, data in files.items()}})
        with (patch("overflow_worker.baseline", return_value="matching"),
              patch("overflow_worker.verify_proof.verify", return_value={}) as verify):
            self.assertEqual(handle(payload, root, root, root, root / "worker.lock")["status"], "accepted")
        self.assertEqual(verify.call_args.kwargs["dependency_seconds"], 5400)
        self.assertEqual(verify.call_args.kwargs["submission_seconds"], 10800)
        self.assertEqual(verify.call_args.kwargs["kernel_seconds"], 3600)
        self.assertEqual(verify.call_args.kwargs["kproof_export_seconds"], 360)
        self.assertEqual(verify.call_args.kwargs["cpus"], 8)
        self.assertEqual(verify.call_args.kwargs["memory_gib"], 16)

        files["base-imports.txt"] = b"Lib.Analytic.Primes\n"
        payload = encoded({"job": "125", "attempt": "c" * 32, "baseline": "matching",
                           "files": {name: base64.b64encode(data).decode() for name, data in files.items()}})
        with (patch("overflow_worker.baseline", return_value="matching"),
              patch("overflow_worker.verify_proof.verify", return_value={}) as verify):
            self.assertEqual(handle(payload, root, root, root, root / "worker.lock")["status"], "accepted")
        self.assertEqual(verify.call_args.kwargs["kernel_seconds"], 13500)
        self.assertEqual(verify.call_args.kwargs["kproof_export_seconds"], 1800)

    def test_native_worker_retries_confirmed_oom_once_in_a_fresh_workspace(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        files = dict.fromkeys(PREPARED_FILES, b"")
        files.update({"proof.lean": b"example : True := trivial\n",
                      "pr.module": b"Conjectures.Goldbach.Test", "task.kind": b"prove"})
        payload = encoded({"job": "125", "attempt": "c" * 32, "baseline": "matching",
                           "files": {name: base64.b64encode(data).decode() for name, data in files.items()}})
        attempts = []

        def oom(_file, work, *_args, cpus, native_deadline, **_kwargs):
            self.assertEqual((work / "proof.lean").read_bytes(), files["proof.lean"])
            self.assertFalse((work / "partial").exists())
            (work / "partial").touch()
            attempts.append((work, cpus, native_deadline))
            raise NativeOutOfMemory()

        with (patch("overflow_worker.baseline", return_value="matching"),
              patch("overflow_worker.host_under_pressure", return_value=False),
              patch("overflow_worker.os.sched_getaffinity", return_value=range(8), create=True),
              patch("overflow_worker.verify_proof.verify", side_effect=oom)):
            self.assertEqual(handle(payload, root, root, root, root / "worker.lock", native=True)["status"],
                             "resource_limit")
        self.assertEqual([attempt[1] for attempt in attempts], [8, 2])
        self.assertNotEqual(attempts[0][0], attempts[1][0])
        self.assertEqual(attempts[0][2], attempts[1][2])

        attempts.clear()
        with (patch("overflow_worker.baseline", return_value="matching"),
              patch("overflow_worker.host_under_pressure", return_value=False),
              patch("overflow_worker.os.sched_getaffinity", return_value=range(4), create=True),
              patch("overflow_worker.verify_proof.verify", side_effect=oom)):
            self.assertEqual(handle(payload, root, root, root, root / "worker.lock", native=True)["status"],
                             "resource_limit")
        self.assertEqual([attempt[1] for attempt in attempts], [4, 2])

        attempts.clear()

        def pinned_oom(*args, native_cpu_affinity, **kwargs):
            self.assertEqual(native_cpu_affinity, (0, 2)[:kwargs["cpus"]])
            return oom(*args, **kwargs)

        with (patch("overflow_worker.baseline", return_value="matching"),
              patch("overflow_worker.host_under_pressure", return_value=False),
              patch("overflow_worker.os.sched_getaffinity", return_value=range(4), create=True),
              patch("overflow_worker.distinct_core_cpus", return_value=(0, 2)),
              patch("overflow_worker.verify_proof.verify", side_effect=pinned_oom)):
            self.assertEqual(handle(payload, root, root, root, root / "worker.lock", native=True,
                                    one_thread_per_core=True)["status"], "resource_limit")
        self.assertEqual([attempt[1] for attempt in attempts], [2, 1])
        self.assertEqual(attempts[0][2], attempts[1][2])

    def test_source_replay_passes_each_limit_to_the_sandbox(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / "work"
        project = root / "project"
        work.mkdir()
        (project / "Conjectures/Goldbach").mkdir(parents=True)
        (project / "Conjectures/Goldbach/Dependency.lean").write_text("-- trusted dependency")
        for file, data in {
            "outside-build-order.txt": "Conjectures.Goldbach.Dependency",
            "pr.module": "Conjectures.Goldbach.Test",
            "proof.lean": "example : True := trivial",
            "statement.txt": "True",
        }.items():
            (work / file).write_text(data)
        limits = []

        def run(command, **_kwargs):
            if command[0] == "bash":
                return subprocess.CompletedProcess(command, 0)
            limits.append(int(command[command.index("--kill-after=10") + 1]))
            self.assertEqual(command[command.index("--cpus") + 1], "8")
            self.assertEqual(command[command.index("--memory") + 1], "16g")
            self.assertEqual(command[command.index("--memory-swap") + 1], "16g")
            if "-o" not in command:
                return subprocess.CompletedProcess(command, 124)
            self.assertIn("--threads=8", command)
            output = Path(command[command.index("-o") + 1]).name
            (work / "build" / output).write_bytes(b"artifact")
            return subprocess.CompletedProcess(command, 0)

        with (patch("verify_proof.check_cache"), patch("verify_proof.os.chown"),
              patch.dict("os.environ", {"GOLDBACH_LEAN_DEP_CACHE": ""}),
              patch("verify_proof.subprocess.check_output", return_value=""),
              patch("verify_proof.subprocess.run", side_effect=run),
              self.assertRaisesRegex(ProofRejected, "30-minute")):
            verify_source("lean/Conjectures/Goldbach/Test.lean", work, project, root, root / "ownership.sh",
                          cpus=8, dependency_seconds=1800, submission_seconds=5400, kernel_seconds=1800)
        self.assertEqual(limits, [1800, 5400, 1800])

    def test_expired_total_window_does_not_launch_another_stage(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        work = root / "work"
        work.mkdir()
        for file, data in {"outside-build-order.txt": "", "pr.module": "Conjectures.Goldbach.Test",
                           "proof.lean": "example : True := trivial", "statement.txt": "True"}.items():
            (work / file).write_text(data)
        with (patch("verify_proof.check_cache"), patch("verify_proof.os.chown"),
              patch.dict("os.environ", {"GOLDBACH_LEAN_DEP_CACHE": ""}),
              patch("verify_proof.subprocess.check_output", return_value=""),
              patch("verify_proof.subprocess.run") as launch,
              self.assertRaisesRegex(ProofRejected, "timeout")):
            verify_source("lean/Conjectures/Goldbach/Test.lean", work, root, root, root / "ownership.sh",
                          job_deadline=0)
        launch.assert_not_called()
