"""Unit tests for formal/deploy/jenkins/control_plane_ingress.py."""

import hashlib
import json
import os
import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import control_plane_ingress as ingress


class FakeControlPlane:
    def __init__(self):
        self.proofs = {}
        self.corrupt_module = None
        self.heartbeats = []
        self.results = []
        self.leased_jobs = []
        self.payloads = {}
        self.job_queue = []

    def index_sha(self):
        raw = json.dumps(
            {m: hashlib.sha256(b).hexdigest() for m, b in sorted(self.proofs.items())},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def make_handler(self):
        cp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _send_json(self, status, obj):
                data = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/api/v1/worker/proofs/sync":
                    sha = cp.index_sha()
                    known = (qs.get("known_sha") or [""])[0]
                    if known == sha:
                        return self._send_json(200, {"up_to_date": True, "sha256": sha})
                    mods = {m: hashlib.sha256(b).hexdigest() for m, b in sorted(cp.proofs.items())}
                    return self._send_json(200, {"up_to_date": False, "sha256": sha, "modules": mods})
                if parsed.path == "/api/v1/worker/proofs/file":
                    mod = (qs.get("module") or [""])[0]
                    raw = cp.proofs[mod]
                    if mod == cp.corrupt_module:
                        raw = b"-- tampered\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("X-Goldbach-File", "lean/" + mod.replace(".", "/") + ".lean")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if parsed.path.startswith("/api/v1/worker/jobs/") and parsed.path.endswith("/payload"):
                    job_id = parsed.path.split("/")[5]
                    if self.headers.get("X-Goldbach-Lease") != "lease-secret":
                        return self._send_json(403, {"error": "bad_lease"})
                    return self._send_json(200, {"files": cp.payloads[job_id]})
                return self._send_json(404, {"error": "not_found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/api/v1/worker/heartbeat":
                    cp.heartbeats.append(body)
                    return self._send_json(200, {"ok": True})
                if self.path == "/api/v1/worker/lease":
                    job = cp.job_queue.pop(0) if cp.job_queue else None
                    if job:
                        cp.leased_jobs.append(job["job_id"])
                    return self._send_json(200, {"job": job})
                if self.path.startswith("/api/v1/worker/jobs/") and self.path.endswith("/result"):
                    job_id = self.path.split("/")[5]
                    cp.results.append((job_id, body))
                    return self._send_json(200, {"ok": True})
                return self._send_json(404, {"error": "not_found"})

        return Handler


class ControlPlaneIngressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        telemetry = patch.multiple(
            ingress,
            _METRICS_JSONL=self.root / "logs" / "verify_metrics.jsonl",
            _FAILURE_ARCHIVE_DIR=self.root / "failures",
            _STATUS_FILE=self.root / "status" / "status.json",
        )
        telemetry.start()
        self.addCleanup(telemetry.stop)
        self.cp = FakeControlPlane()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.cp.make_handler())
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.httpd.shutdown)
        self.addCleanup(self.httpd.server_close)
        port = self.httpd.server_address[1]
        self.client = ingress.ControlPlaneClient(f"http://127.0.0.1:{port}", "tok-worker")

    def test_overlay_cache_verifies_sha256_and_never_advances_on_corruption(self):
        self.cp.proofs["Conjectures.Goldbach.A"] = b"theorem a : True := trivial\n"
        cache = ingress.ProofOverlayCache(self.client, self.root / "overlay", "w1")

        self.cp.corrupt_module = "Conjectures.Goldbach.A"
        snap_bad = cache.sync()
        self.assertEqual(cache.known_verified_sha, "")
        self.assertEqual(snap_bad.name, "empty")

        self.cp.corrupt_module = None
        snap_ok = cache.sync()
        self.assertEqual(cache.known_verified_sha, self.cp.index_sha())
        self.assertEqual(
            (snap_ok / "lean/Conjectures/Goldbach/A.lean").read_bytes(),
            b"theorem a : True := trivial\n",
        )
        self.assertEqual(cache.sync(), snap_ok)

    def test_ingress_run_once_executes_verify_and_reports_result(self):
        self.cp.proofs["Conjectures.Goldbach.Dep"] = b"theorem dep : True := trivial\n"
        self.cp.job_queue.append({
            "job_id": "job_99",
            "kind": "verify",
            "target_id": "L-goldbach-99",
            "lease_token": "lease-secret",
            "payload": {
                "task_id": "L-goldbach-99",
                "module": "Conjectures.Goldbach.Demo99",
                "entry_file": "lean/Conjectures/Goldbach/Demo99.lean",
                "statement": "True",
                "kind": "prove",
                "imports": ["Conjectures.Goldbach.Dep"],
            },
        })
        self.cp.payloads["job_99"] = {
            "lean/Conjectures/Goldbach/Demo99.lean": "theorem demo99 : True := trivial\n"
        }

        seen = {}

        def fake_verify(job, files, **kwargs):
            seen["job_id"] = job["job_id"]
            seen["files"] = files
            seen["snapshot"] = kwargs["overlay_snapshot"]
            seen["is_assembly"] = kwargs["is_assembly"]
            return {"verdict": "accepted", "manifest": {"engine": "elastic-ci"}, "diagnostic": "", "elapsed_ms": 12}

        base = self.root / "base"
        base.mkdir()
        (base / "PROOF_MERGE_REVISION").write_text("abcdef1234567890\n", encoding="utf-8")

        worker = ingress.ControlPlaneIngress(
            client=self.client,
            worker_id="elastic-test-1",
            capabilities=["standard", "statement"],
            slots=1,
            proof_base=base,
            toolchain=self.root / "toolchain",
            ownership_check=self.root / "own.sh",
            overlay_dir=self.root / "overlay",
            verify_job_fn=fake_verify,
            check_statement_fn=lambda *_a, **_kw: {"verdict": "accepted", "manifest": {}, "diagnostic": "", "elapsed_ms": 1},
        )
        worker.send_heartbeat()
        self.assertTrue(worker.run_once())
        self.assertFalse(worker.run_once())

        self.assertEqual(len(self.cp.heartbeats), 1)
        self.assertEqual(self.cp.heartbeats[0]["base_revision"], "abcdef1234567890")
        self.assertEqual(seen["job_id"], "job_99")
        self.assertFalse(seen["is_assembly"])
        self.assertTrue((seen["snapshot"] / "lean/Conjectures/Goldbach/Dep.lean").is_file())
        self.assertEqual(len(self.cp.results), 1)
        self.assertEqual(self.cp.results[0][0], "job_99")
        self.assertEqual(self.cp.results[0][1]["verdict"], "accepted")
        self.assertEqual(self.cp.results[0][1]["lease_token"], "lease-secret")
        self.assertFalse(ingress._FAILURE_ARCHIVE_DIR.exists())
        self.assertEqual(json.loads(ingress._METRICS_JSONL.read_text())["verdict"], "ACCEPTED")
        self.assertEqual(json.loads(ingress._STATUS_FILE.read_text())["slots_busy"], 0)

    @unittest.skipUnless(os.name == "posix", "archive ownership and mode bits require POSIX")
    def test_rejected_verify_creates_a_private_shared_archive(self):
        job_id = "job_denied"
        entry = "lean/Proof.lean"
        source = "-- π\ntheorem candidate : True := trivial\n"
        self.cp.job_queue.append({
            "job_id": job_id, "kind": "verify", "lease_token": "lease-secret",
            "payload": {"task_id": "test-task", "entry_file": entry},
        })
        self.cp.payloads[job_id] = {entry: source}
        worker = ingress.ControlPlaneIngress(
            client=self.client, worker_id="test", capabilities=["standard"], slots=1,
            proof_base=self.root, toolchain=self.root, ownership_check=self.root / "own.sh",
            overlay_dir=self.root / "overlay", check_statement_fn=self.fail,
            verify_job_fn=lambda *_a, **_kw: {"verdict": "rejected", "diagnostic": "wrong goal"},
        )
        root = ingress._FAILURE_ARCHIVE_DIR
        root.mkdir(mode=0o700)  # The existing Jenkins archive owns the root.
        old_mask = os.umask(0o022)  # production service
        try:
            self.assertTrue(worker.run_once())
        finally:
            os.umask(old_mask)

        record, = root.glob("*/*/v3-job_denied/failure.json")
        job = record.parent
        for directory in (root, job.parent.parent, job.parent, job):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700, directory)
        for path in (record, job / "source.lean"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
        doc = json.loads(record.read_text())
        self.assertEqual((doc["verdict"], doc["reason"], doc["source_status"]), ("REJECTED", "wrong goal", "saved"))
        self.assertEqual((job / "source.lean").read_text(encoding="utf-8"), source)
        self.assertEqual(self.cp.results[0][1]["verdict"], "rejected")

    @unittest.skipUnless(os.name == "posix", "archive ownership and mode bits require POSIX")
    def test_parallel_writes_reuse_or_repair_an_existing_hour(self):
        instant = datetime(2026, 12, 7, 3, tzinfo=timezone(timedelta(hours=8))).timestamp()
        for existing_mode in (0o700, 0o755):
            with self.subTest(existing_mode=existing_mode):
                root = self.root / f"archive-{existing_mode:o}"
                root.mkdir(mode=0o700)
                day = root / "2026-12-07"
                hour = day / "03"
                old_job = hour / "v3-job_0"
                old_job.mkdir(parents=True)
                for directory in (day, hour, old_job):
                    directory.chmod(existing_mode)
                legacy = hour / "job-7"
                legacy.mkdir(mode=0o700)
                (legacy / "proof.lean").write_text("-- original")

                def write(i):
                    ingress._record_v3_telemetry(
                        "worker", {"job_id": f"job_{i}"}, {"verdict": "error"},
                        bundle_files={"Proof.lean": f"-- proof {i}"},
                    )

                with (
                    patch.object(ingress, "_FAILURE_ARCHIVE_DIR", root),
                    patch.object(ingress.time, "time", return_value=instant),
                ):
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        list(pool.map(write, range(4)))
                    # A repeat without the bundle must retain the previously archived source.
                    ingress._record_v3_telemetry("worker", {"job_id": "job_0"}, {"verdict": "error"})
                for directory in (day, hour, old_job):
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                for i in range(4):
                    job = hour / f"v3-job_{i}"
                    self.assertEqual(json.loads((job / "failure.json").read_text())["source_status"], "saved")
                    self.assertEqual((job / "source.lean").read_text(), f"-- proof {i}")
                self.assertEqual((legacy / "proof.lean").read_text(), "-- original")

    @unittest.skipUnless(os.name == "posix", "archive ownership and mode bits require POSIX")
    def test_archive_refuses_untrusted_directories(self):
        root = ingress._FAILURE_ARCHIVE_DIR
        root.mkdir(mode=0o700)
        outside = self.root / "outside"
        outside.mkdir()
        outside.chmod(0o755)
        with self.assertRaises(PermissionError):
            ingress._private_archive_dir(outside, root=True)
        link = root / "2026-12-07"
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            ingress._private_archive_dir(link)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o755)
        writable = root / "2026-12-08"
        writable.mkdir()
        writable.chmod(0o777)
        with self.assertRaises(PermissionError):
            ingress._private_archive_dir(writable)

    @unittest.skipUnless(os.name == "posix", "archive ownership and mode bits require POSIX")
    def test_metrics_io_error_does_not_drop_the_failure_archive(self):
        ingress._METRICS_JSONL.parent.touch()
        with self.assertLogs(ingress.LOG, level="WARNING"):
            ingress._record_v3_telemetry("worker", {"job_id": "job_io"}, {"verdict": "error"})
        self.assertEqual(stat.S_IMODE(ingress._FAILURE_ARCHIVE_DIR.stat().st_mode), 0o700)
        record, = ingress._FAILURE_ARCHIVE_DIR.glob("*/*/v3-job_io/failure.json")
        self.assertEqual(json.loads(record.read_text())["source_status"], "none")

    def test_ingress_resolves_proof_base_per_job(self):
        gen1 = self.root / "gen1"
        gen2 = self.root / "gen2"
        gen1.mkdir()
        gen2.mkdir()
        current = self.root / "current"
        current.symlink_to(gen1)
        seen = []

        def fake_check(job, **kwargs):
            seen.append(kwargs["proof_base"])
            return {"verdict": "accepted", "manifest": {}, "diagnostic": "", "elapsed_ms": 1}

        worker = ingress.ControlPlaneIngress(
            client=self.client,
            worker_id="elastic-test-1",
            capabilities=["statement"],
            slots=1,
            proof_base=current,
            toolchain=self.root / "toolchain",
            ownership_check=self.root / "own.sh",
            overlay_dir=self.root / "overlay",
            check_statement_fn=fake_check,
            verify_job_fn=fake_check,
        )
        current.unlink()
        current.symlink_to(gen2)
        self.cp.job_queue.append({
            "job_id": "job_100",
            "kind": "check_statement",
            "lease_token": "lease-secret",
        })
        self.assertTrue(worker.run_once())
        self.assertEqual(seen, [gen2.resolve()])

    def test_load_token_supports_token_file(self):
        tok_file = self.root / "worker.token"
        tok_file.write_text("gb_test_secret\n", encoding="utf-8")
        self.assertEqual(ingress.load_token("", str(tok_file)), "gb_test_secret")
        self.assertEqual(ingress.load_token("direct_tok", str(tok_file)), "direct_tok")


if __name__ == "__main__":
    unittest.main()
