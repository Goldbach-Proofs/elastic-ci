"""Consume a durable Goldbach KProof source audit or fallback."""

import argparse
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

import kproof_certificate as certificate
import kproof_sidecar as sidecar
from kproof_sidecar_service import DEPS_CACHE, SNAPSHOT, authoritative_keys, trusted_file
from verdict_manifest import module_path
from verify_proof import ProofRejected, verify


def fingerprint(manifest):
    normalized = {
        name: sorted(value, key=lambda item: item["module"]) if name in ("rests_on", "defs") else value
        for name, value in manifest.items()
    }
    return hashlib.sha256(certificate.encoded(normalized)).hexdigest()


def stop(_signal, _frame):
    raise KeyboardInterrupt


def replay(args, lease):
    run, attempt, context = lease["run"], lease["attempt"], lease["context"]
    spool = args.state / "inbox" / f"{run}.{attempt}"
    package = json.loads(trusted_file(spool / "delivery.json", 4096).read_bytes())
    if not SNAPSHOT.fullmatch(package["snapshot"]):
        raise ValueError("Invalid pinned proof snapshot")
    base = (args.bases / package["snapshot"]).resolve(strict=True)
    if base.parent != args.bases:
        raise ValueError("Proof snapshot is outside the configured store")
    revision = (base / "PROOF_MERGE_REVISION").read_text().strip()
    catalogue = (base / "CATALOGUE_REVISION").read_text().strip()

    with tempfile.TemporaryDirectory(prefix="source-followup-", dir=args.state) as raw:
        work = Path(raw)
        for name in certificate.PREPARED_FILES:
            bound = certificate.MAX_SOURCE_BYTES if name == "proof.lean" else 65_536
            shutil.copyfile(trusted_file(spool / name, bound), work / name)
        expected = certificate.expected(context["job"], context["attempt"], context["request_sha256"],
                                        work, base, revision, catalogue)
        if expected != context:
            raise ValueError("The source follow-up has a different guarded request")
        cache = work / "cache"
        cache.mkdir()
        dependencies = (work / "outside-build-order.txt").read_text().splitlines()
        for key in authoritative_keys(dependencies, work, base / "lean"):
            name = key + ".olean"
            try:
                shutil.copyfile(trusted_file(DEPS_CACHE / name, 512 * 1024**2), cache / name)
            except FileNotFoundError:
                pass
        os.environ["GOLDBACH_LEAN_DEP_CACHE"] = str(cache)
        containers = set()

        def track(name, started):
            if started:
                containers.add(name)

        try:
            file = "lean/" + module_path(context["module"])
            return verify(file, work, base / "lean", args.toolchain, args.ownership_check, on_container=track)
        finally:
            if containers:
                subprocess.run(["docker", "rm", "-f", *containers], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=12, check=False)


def verify_next(db, args):
    lease = sidecar.claim_followup(db, args.kind, lease_seconds=args.timeout + 30)
    if lease is None:
        return {"status": "empty"}
    started = time.monotonic()
    signal.alarm(args.timeout)
    status = "ACCEPTED"
    try:
        manifest = replay(args, lease)
    except ProofRejected:
        status, manifest = "REJECTED", None
    finally:
        signal.alarm(0)
    run, attempt = lease["run"], lease["attempt"]
    result = {"status": status.lower(), "run": run, "seconds": round(time.monotonic() - started, 3)}
    fallback = None
    if args.kind == "source_fallback":
        _, _, _, gap, head = sidecar.registration(db, run, attempt)
        fallback = {"lemma_id": gap, "kind": "prove", "module": lease["context"]["module"], "head_sha": head,
                    "verdict": status, "manifest": manifest, "run_id": run, "run_attempt": attempt}
    else:
        row = db.execute("SELECT payload FROM desk_outbox WHERE run=? AND attempt=?", (run, attempt)).fetchone()
        if row is None:
            raise ValueError("An audit requires the preceding kernel verdict")
        previous = json.loads(row[0])
        result["matches_kernel"] = status == previous["verdict"] and (
            manifest is not None and fingerprint(manifest) == fingerprint(previous["manifest"])
        )
    if manifest is not None:
        result["manifest_sha256"] = fingerprint(manifest)
    if not sidecar.complete_followup(db, lease, result, fallback_verdict=fallback):
        raise ValueError("The source follow-up lease is no longer active")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("state", "database", "bases", "toolchain", "ownership-check"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--kind", choices=("source_fallback", "source_audit"), required=True)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    args.bases = args.bases.resolve(strict=True)
    if not 30 <= args.timeout <= 7170:
        parser.error("Source follow-up time must stay within the CI lease")
    signal.signal(signal.SIGALRM, stop)
    signal.signal(signal.SIGTERM, stop)
    with closing(sqlite3.connect(args.database.resolve(strict=True).as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        print(json.dumps(verify_next(db, args)), flush=True)


if __name__ == "__main__":
    main()
