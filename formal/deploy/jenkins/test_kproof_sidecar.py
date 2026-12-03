import concurrent.futures
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

import event_jobs
import kproof_sidecar
from desk_outbox import mark_active_job


class KProofSidecarTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.path = Path(self.root.name) / "shadow.sqlite"
        self.db = self.connect()
        self.addCleanup(self.db.close)
        event_jobs.initialize(self.db)
        kproof_sidecar.initialize(self.db)
        with self.db:
            self.db.execute("INSERT INTO ci_jobs VALUES (1, 'authoritative', ?, 0, 'bundle', 'test')", ("f" * 40,))
        self.context = {"job": "1", "module": "Conjectures.Goldbach.Example"}
        self.run_id = event_jobs.desk_run_id(self.db, 1)
        kproof_sidecar.register(self.db, job=1, run=self.run_id, attempt=1, context=self.context, gap="L-example")

    def connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def consume(self, fn, db=None):
        return kproof_sidecar.consume(db or self.db, run=self.run_id, attempt=1, context=self.context,
                                      verify_delivery=fn)

    @staticmethod
    def accepted(label):
        return {"status": "verified", "manifest": {"verified_by": label}, "audit": True, "seconds": 12}

    def test_racing_receipts_write_one_verdict_and_one_audit(self):
        ready = threading.Barrier(2, timeout=5)

        def run(label):
            def verify():
                ready.wait()
                return self.accepted(label)
            with closing(self.connect()) as db:
                return self.consume(verify, db)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, ("first", "second")))
        self.assertEqual([r["status"] for r in results], ["accepted", "accepted"])
        self.assertEqual(sum(bool(r.get("duplicate")) for r in results), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM desk_outbox").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT kind FROM kproof_followups").fetchall(), [("source_audit",)])

    def test_repeated_invalid_delivery_only_queues_one_original_request(self):
        rejected = self.consume(lambda: {"status": "fallback", "reason": "invalid_signature"})

        def should_not_replay():
            self.fail("A terminal delivery must be deduplicated before replay")

        self.assertEqual(self.consume(should_not_replay), dict(rejected, duplicate=True))
        self.assertEqual(self.db.execute("SELECT count(*) FROM desk_outbox").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT kind, reason FROM kproof_followups").fetchall(),
                         [("source_fallback", "invalid_signature")])

    def test_running_original_remains_owner_of_the_run(self):
        mark_active_job(self.db, 1)
        result = self.consume(lambda: self.accepted("worker"))
        self.assertEqual(result["status"], "original")
        self.assertEqual(self.db.execute("SELECT count(*) FROM desk_outbox").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM kproof_followups").fetchone()[0], 0)

    def test_expired_fallback_lease_can_be_reclaimed_once(self):
        self.consume(lambda: {"status": "fallback", "reason": "invalid_signature"})
        first = kproof_sidecar.claim_followup(self.db, "source_fallback", lease_seconds=30, now=100)
        self.assertIsNone(kproof_sidecar.claim_followup(self.db, "source_fallback", lease_seconds=30, now=129))
        retry = kproof_sidecar.claim_followup(self.db, "source_fallback", lease_seconds=30, now=131)
        self.assertFalse(kproof_sidecar.complete_followup(self.db, first, {"status": "accepted"}))
        self.assertTrue(kproof_sidecar.complete_followup(self.db, retry, {"status": "accepted"}))
        self.assertIsNone(kproof_sidecar.claim_followup(self.db, "source_fallback", lease_seconds=30, now=190))


if __name__ == "__main__":
    unittest.main()
