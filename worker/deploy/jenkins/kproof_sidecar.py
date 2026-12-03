"""Commit a fast proof decision and its follow-up to the CI delivery queue."""

import json
import time
import uuid

from desk_outbox import ACTIVE_HEARTBEAT_TTL, enqueue_in_transaction, initialize as initialize_outbox
from kproof_certificate import encoded


def initialize(db):
    initialize_outbox(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS kproof_sidecar_runs (
            run INTEGER NOT NULL,
            attempt INTEGER NOT NULL,
            job INTEGER NOT NULL,
            context BLOB NOT NULL,
            gap TEXT NOT NULL,
            head TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            result BLOB,
            PRIMARY KEY (run, attempt),
            UNIQUE (job, attempt),
            CHECK (status IN ('queued','accepted','fallback','original'))
        );
        CREATE TABLE IF NOT EXISTS kproof_followups (
            run INTEGER NOT NULL,
            attempt INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('source_audit','source_fallback')),
            reason TEXT,
            dispatched INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_until INTEGER NOT NULL DEFAULT 0,
            result BLOB,
            PRIMARY KEY (run, attempt, kind),
            FOREIGN KEY (run, attempt) REFERENCES kproof_sidecar_runs(run, attempt)
        );
    """)


def register(db, *, job, run, attempt, context, gap):
    """Register only a preauthorized ordinary proof owned by the current dispatcher."""
    if type(attempt) is not int or attempt < 1 or context["job"] != str(job):
        raise ValueError("Invalid proof sidecar run identity")
    with db:
        row = db.execute("""SELECT ci_jobs.sha FROM ci_jobs
                  JOIN desk_runs ON ci_jobs.id=desk_runs.job_id
                  WHERE ci_jobs.id=? AND desk_runs.run_id=? AND ci_jobs.kind='authoritative'""",
                         (job, run)).fetchone()
        if not row:
            raise ValueError("The sidecar requires an established authoritative CI run")
        db.execute("""INSERT OR IGNORE INTO kproof_sidecar_runs(run, attempt, job, context, gap, head)
                      VALUES (?, ?, ?, ?, ?, ?)""",
                   (run, attempt, job, encoded(context), gap, row[0]))
        previous = db.execute("""SELECT job, context, gap, head FROM kproof_sidecar_runs
                          WHERE run=? AND attempt=?""", (run, attempt)).fetchone()
        if previous != (job, encoded(context), gap, row[0]):
            raise ValueError("The CI run is already registered with a different proof context")


def registration(db, run, attempt):
    row = db.execute("""SELECT status, result, context, gap, head FROM kproof_sidecar_runs
                     WHERE run=? AND attempt=?""", (run, attempt)).fetchone()
    if not row:
        raise ValueError("Unexpected proof certificate delivery")
    return row


def original_in_progress(db, run):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='active_formal_jobs'").fetchone():
        return db.execute("""SELECT 1 FROM active_formal_jobs AS active
                            JOIN desk_runs ON desk_runs.job_id=active.job_id
                            WHERE desk_runs.run_id=? AND active.heartbeat_at>?""",
                          (run, int(time.time()) - ACTIVE_HEARTBEAT_TTL)).fetchone() is not None
    return False


def consume(db, *, run, attempt, context, verify_delivery, final_on_failure=True):
    """Use one terminal decision even if workers race or their delivery is retried."""
    current, recorded, expected, _, _ = registration(db, run, attempt)
    if expected != encoded(context):
        raise ValueError("Certificate delivery refers to a different guarded CI request")
    if current != "queued":
        return {**json.loads(recorded), "duplicate": True}

    decision = verify_delivery()
    if decision["status"] == "fallback" and not final_on_failure:
        return {"status": "awaiting_other_worker", "reason": decision["reason"]}
    if decision["status"] not in ("verified", "fallback"):
        raise ValueError("Unexpected certificate verification result")

    with db:
        db.execute("BEGIN IMMEDIATE")
        current, recorded, expected, gap, head = registration(db, run, attempt)
        if current != "queued":
            return {**json.loads(recorded), "duplicate": True}
        if (db.execute("SELECT 1 FROM desk_outbox WHERE run=? AND attempt=?", (run, attempt)).fetchone()
                or original_in_progress(db, run)):
            status = "original"
            result = {"status": status, "run": run}
        elif decision["status"] == "verified":
            payload = {
                "lemma_id": gap, "kind": "prove", "module": context["module"], "head_sha": head,
                "verdict": "ACCEPTED", "manifest": decision["manifest"], "run_id": run, "run_attempt": attempt,
            }
            enqueue_in_transaction(db, payload)
            status = "accepted"
            result = {"status": status, "run": run, "audit": decision["audit"], "seconds": decision["seconds"]}
            if decision["audit"]:
                db.execute("INSERT INTO kproof_followups(run, attempt, kind) VALUES (?, ?, 'source_audit')",
                           (run, attempt))
        else:
            status = "fallback"
            result = {"status": status, "run": run, "reason": decision["reason"]}
            db.execute("INSERT INTO kproof_followups(run, attempt, kind, reason) VALUES (?, ?, 'source_fallback', ?)",
                       (run, attempt, decision["reason"]))
        db.execute("""UPDATE kproof_sidecar_runs SET status=?, result=?
                   WHERE run=? AND attempt=?""", (status, encoded(result), run, attempt))
        return result


def claim_followup(db, kind, *, lease_seconds, now=None):
    """Lease a queued source task so a failed dispatcher can safely retry it."""
    if kind not in ("source_fallback", "source_audit") or type(lease_seconds) is not int or not 1 <= lease_seconds <= 7200:
        raise ValueError("Invalid source follow-up lease")
    timestamp = int(time.time()) if now is None else now
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT f.run, f.attempt, j.job, f.reason, j.context
                            FROM kproof_followups f JOIN kproof_sidecar_runs j
                              ON j.run=f.run AND j.attempt=f.attempt
                            WHERE f.kind=? AND f.dispatched=0 AND f.lease_until<=?
                            ORDER BY f.run LIMIT 1""", (kind, timestamp)).fetchone()
        if row is None:
            return None
        run, attempt, job, reason, context = row
        token = uuid.uuid4().hex
        db.execute("""UPDATE kproof_followups SET lease_token=?, lease_until=?
                      WHERE run=? AND attempt=? AND kind=?""",
                   (token, timestamp + lease_seconds, run, attempt, kind))
        return {"run": run, "attempt": attempt, "job": job, "kind": kind, "reason": reason,
                "context": json.loads(context), "lease_token": token}


def complete_followup(db, lease, result, *, fallback_verdict=None):
    """Record the source outcome once, atomically with an isolated fallback verdict."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute("""UPDATE kproof_followups SET dispatched=1, result=?, lease_until=0
                                WHERE run=? AND attempt=? AND kind=? AND dispatched=0 AND lease_token=?""",
                             (encoded(result), lease["run"], lease["attempt"], lease["kind"], lease["lease_token"]))
        if not updated.rowcount:
            return False
        if fallback_verdict is not None:
            _, _, _, gap, head = registration(db, lease["run"], lease["attempt"])
            if (lease["kind"] != "source_fallback" or fallback_verdict["run_id"] != lease["run"]
                    or fallback_verdict["run_attempt"] != lease["attempt"]
                    or fallback_verdict["module"] != lease["context"]["module"]
                    or fallback_verdict["lemma_id"] != gap or fallback_verdict["head_sha"] != head
                    or fallback_verdict["kind"] != "prove"):
                raise ValueError("The source verdict belongs to a different follow-up")
            enqueue_in_transaction(db, fallback_verdict)
        return True
