"""Send bounded source replay to a temporary verifier when configured."""

import json
import logging
import os
import re
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path

from elastic_native import ELASTIC_MEMORY_BYTES
from overflow_worker import ELASTIC_CASE_SECONDS, ELASTIC_MAX_PROOF, RETRYABLE, dispatch, request_for
from verify_proof import ProofCancelled, ProofRejected


ELASTIC_MAX_HEARTBEATS = 2_000_000
HEARTBEATS = re.compile(rb"\bset_option\s+maxHeartbeats\b([^\r\n]*)")
HEARTBEAT_VALUE = re.compile(rb"[ \t]+([0-9]+(?:_[0-9]+)*)(?=\s|$)")
GRH_MODULE = re.compile(
    rb"(?m)^(?:import[ \t]+)?(?:ResearchSupport\.GRH(?:Source)?(?:[.\s]|$)"
    rb"|(?:Lib|New)\.|(?:Main|Statements)(?:\s|$))",
)
WHOLE_MATHLIB = re.compile(rb"(?m)^import[ \t]+Mathlib[ \t]*\r?$")
ROUTING_FILE = Path("/etc/goldbach-ci/elastic-routing.json")


def load_routing():
    """Snapshot the operator's routing policy at the start of a formal job."""
    try:
        policy = json.loads(ROUTING_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        config = os.environ.get("GOLDBACH_ELASTIC_SSH_CONFIG")
        deadline = os.environ.get("GOLDBACH_ELASTIC_ACCEPT_UNTIL")
        return config, deadline
    except (OSError, ValueError):
        logging.warning("Cannot read elastic routing policy; using main CI", exc_info=True)
        return None, None
    if isinstance(policy, dict):
        if policy.get("enabled") is False:
            return None, None
        config, deadline = policy.get("ssh_config"), policy.get("accept_until")
        if (policy.get("enabled") is True and isinstance(config, str)
                and Path(config).is_absolute() and type(deadline) is int and deadline > 0):
            return config, str(deadline)
    logging.warning("Invalid elastic routing policy; using main CI")
    return None, None


def proof_destination(work, *, throttled=False, peak_memory_bytes=None):
    if throttled or (work / "task.kind").read_text().strip() != "prove":
        return "main"
    if type(peak_memory_bytes) is int and peak_memory_bytes >= ELASTIC_MEMORY_BYTES:
        return "main"
    key = (work / "gap.id").read_text().strip()
    catalogue = json.loads((work / "gaps.json").read_text(encoding="utf-8"))
    gap = next((item for item in catalogue["gaps"] if item["id"] == key), None)
    if gap is None or gap.get("challenge_only") or gap.get("role") in {"endpoint", "target"}:
        return "main"
    proof = work / "proof.lean"
    if proof.stat().st_size > ELASTIC_MAX_PROOF:
        return "main"
    source = proof.read_bytes()
    for option in HEARTBEATS.findall(source):
        value = HEARTBEAT_VALUE.match(option)
        if not value:
            return "main"
        digits = value[1].replace(b"_", b"").lstrip(b"0")
        if not digits or len(digits) > len(str(ELASTIC_MAX_HEARTBEATS)) or int(digits) > ELASTIC_MAX_HEARTBEATS:
            return "main"
    # Warm GRH stays on main until a trusted cache source can attest to the
    # required closure for this specific worker and attempt.
    if GRH_MODULE.search(source) or GRH_MODULE.search((work / "base-imports.txt").read_bytes()):
        return "main"
    return "elastic"


def verify_prepared(file, work, base, toolchain, ownership_check, verify_local, *,
                    job_id, local_slot=None, throttled=False, peak_memory_bytes=None, on_container=None,
                    cancelled=None, routing=None, cache_plan_for=None):
    config, accept_until = load_routing() if routing is None else routing

    def main():
        with local_slot if local_slot is not None else nullcontext():
            return verify_local(file, work, base / "lean", toolchain, ownership_check,
                                on_container=on_container, cancelled=cancelled)

    expired = accept_until is not None and (not accept_until.isdecimal() or time.time() >= int(accept_until))
    if WHOLE_MATHLIB.search((work / "proof.lean").read_bytes()):
        logging.warning("Proof %s imports all of Mathlib. Suggest minimizing imports in a local scratch copy.", job_id)
    if not config or expired or proof_destination(
        work, throttled=throttled, peak_memory_bytes=peak_memory_bytes,
    ) == "main":
        return main()

    command = [
        "ssh", "-F", config, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
        "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "goldbach-elastic",
    ]
    try:
        readiness = subprocess.run([*command, "ready"], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        readiness = None
    if readiness is None or readiness.returncode != 0 or readiness.stdout != b"ready\n":
        logging.info("Elastic verifier unavailable before dispatch for job %s; replaying on main", job_id)
        return main()

    if cancelled is not None and cancelled.is_set():
        raise ProofCancelled("Proof verification cancelled before elastic dispatch")
    cache_plan = None
    if cache_plan_for is not None:
        try:
            cache_plan = cache_plan_for(base, work, toolchain)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            logging.info("Elastic cache plan unavailable for job %s (%s)", job_id, type(error).__name__)
    payload = request_for(job_id, work, base, toolchain, ownership_check, cache_plan=cache_plan)
    logging.info("Dispatching source replay for job %s to elastic verifier", job_id)
    try:
        receipt = dispatch([*command, "verify"], payload, ELASTIC_CASE_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if cancelled is not None and cancelled.is_set():
            raise ProofCancelled("Proof verification cancelled during elastic replay") from None
        logging.info("Elastic replay unavailable for job %s (%s); replaying on main", job_id, type(error).__name__)
        return main()
    if cancelled is not None and cancelled.is_set():
        raise ProofCancelled("Proof verification cancelled during elastic replay")
    status = receipt["status"]
    if status == "accepted":
        return receipt["manifest"]
    if status == "rejected":
        raise ProofRejected(receipt["reason"])
    if status in RETRYABLE:
        logging.info("Elastic verifier returned %s for job %s; replaying on main", status, job_id)
    return main()
