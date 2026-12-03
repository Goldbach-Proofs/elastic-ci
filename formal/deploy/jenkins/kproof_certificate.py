"""Authenticate elastic proof certificates before independent kernel replay."""

import base64
import hashlib
import hmac
import json
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from verdict_manifest import PROOF_MODULE
from verify_proof import ProofRejected

WORKER = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
REVISION = re.compile(r"[a-f0-9]{40}")
ATTEMPT = re.compile(r"[a-f0-9]{32}")
SHA256 = re.compile(r"[a-f0-9]{64}")
JOB = re.compile(r"[1-9][0-9]{0,17}")
MAX_CERTIFICATE_BYTES = 64 * 1024**2
MAX_SOURCE_BYTES = 512 * 1024
MAX_POLICY_BYTES = 65_536
MAX_REPLAY_SECONDS = 58
PREPARED_FILES = ("proof.lean", "statement.txt", "pr.module", "task.kind", "base-imports.txt", "outside-build-order.txt")


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def read_hash(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def expected(job, attempt, request_sha256, work, base, revision, catalogue):
    """Bind a certificate to the authoritative guarded request and pinned checker."""
    if (not JOB.fullmatch(str(job)) or not ATTEMPT.fullmatch(attempt)
            or not SHA256.fullmatch(request_sha256)
            or not REVISION.fullmatch(revision) or not REVISION.fullmatch(catalogue)):
        raise ValueError("Invalid authoritative certificate identity")
    module = (work / "pr.module").read_text().strip()
    if not PROOF_MODULE.fullmatch(module) or (work / "task.kind").read_text().strip() != "prove":
        raise ValueError("Proof kind is outside the certificate lane")
    return {
        "job": str(job), "attempt": attempt, "request_sha256": request_sha256,
        "proof_merge_revision": revision, "catalogue_revision": catalogue, "module": module,
        "checker_sha256": read_hash(base / "lean/.lake/build/bin/checklemma"),
        "prepared_sha256": {name: read_hash(work / name) for name in PREPARED_FILES},
        "source_bytes": (work / "proof.lean").stat().st_size,
    }


def signed_bytes(request, worker, kproof):
    size = kproof.stat().st_size
    if not WORKER.fullmatch(worker) or not 0 < size <= MAX_CERTIFICATE_BYTES:
        raise ValueError("Invalid worker or certificate size")
    return encoded({"schema": 1, "request": request, "worker": worker,
                    "certificate_bytes": size, "certificate_sha256": read_hash(kproof)})


def trusted_policy(path):
    with path.open("rb") as policy_file:
        info = path.stat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise ValueError("Certificate policy must be root-owned and protected")
        data = policy_file.read(MAX_POLICY_BYTES + 1)
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError("Oversized certificate policy")
    policy = json.loads(data)
    if (policy.get("enabled") is not True or type(policy.get("max_source_bytes")) is not int
            or not 0 < policy["max_source_bytes"] <= MAX_SOURCE_BYTES
            or type(policy.get("audit_percent")) is not int or not 0 <= policy["audit_percent"] <= 100
            or not isinstance(policy.get("workers"), dict)):
        raise ValueError("Certificate lane is disabled or its settings are invalid")
    return policy


def verify_ed25519(message, signature, key_path):
    try:
        signature = base64.b64decode(signature, validate=True)
    except (ValueError, TypeError):
        return False
    key = Path(key_path)
    if len(signature) != 64 or not key.is_absolute() or key.is_symlink():
        return False
    info = key.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        return False
    with tempfile.TemporaryDirectory(prefix="goldbach-cert-signature-") as temporary:
        path = Path(temporary)
        signed = path / "signed"
        signed.write_bytes(message)
        sig = path / "signature"
        sig.write_bytes(signature)
        completed = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(key), "-rawin",
             "-in", str(signed), "-sigfile", str(sig)], timeout=4,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return completed.returncode == 0


def should_audit(job, request_sha256, percentage, salt):
    # Use server-only entropy and stable request identity across a worker race.
    digest = hmac.digest(salt, encoded([job, request_sha256]), "sha256")
    return int.from_bytes(digest[:8], "big") * 100 < percentage * 2**64


def evaluate(request, worker, signature, kproof, policy_path, then_verify, *, audit_salt):
    """Return an eligible manifest or a typed decision to use the main lane."""
    started = time.monotonic()
    try:
        policy = trusted_policy(policy_path)
        if (not WORKER.fullmatch(worker) or worker not in policy["workers"]
                or request["source_bytes"] > policy["max_source_bytes"] or kproof.is_symlink()):
            return {"status": "fallback", "reason": "outside_canary"}
        if policy["audit_percent"] and len(audit_salt) < 32:
            return {"status": "fallback", "reason": "audit_unavailable"}
        message = signed_bytes(request, worker, kproof)
        if not verify_ed25519(message, signature, policy["workers"][worker]):
            return {"status": "fallback", "reason": "invalid_signature"}
        manifest = then_verify()
        if not isinstance(manifest, dict) or not manifest:
            return {"status": "fallback", "reason": "empty_kernel_result"}
    except ProofRejected:
        return {"status": "fallback", "reason": "kernel_rejection"}
    except (OSError, ValueError, KeyError, TypeError, TimeoutError, RuntimeError, subprocess.SubprocessError):
        return {"status": "fallback", "reason": "certificate_unavailable"}
    elapsed = time.monotonic() - started
    if elapsed >= MAX_REPLAY_SECONDS:
        return {"status": "fallback", "reason": "certificate_timeout"}
    return {
        "status": "verified", "manifest": manifest, "seconds": round(elapsed, 3),
        "audit": should_audit(request["job"], request["request_sha256"], policy["audit_percent"], audit_salt),
    }
