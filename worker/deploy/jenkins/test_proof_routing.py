import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from proof_routing import ELASTIC_MAX_PROOF, ELASTIC_MEMORY_BYTES, load_routing, proof_destination, verify_prepared
from verify_proof import ProofRejected


class ProofRoutingTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.local = Mock(return_value={"local": True})
        self.work.joinpath("gap.id").write_text("L-pilot-child")
        self.work.joinpath("task.kind").write_text("prove")
        self.work.joinpath("proof.lean").write_text("example : True := trivial\n")
        self.work.joinpath("base-imports.txt").touch()
        self.set_gap({"route_parent": "L-pilot-parent", "cut_origin": {"position": 1}})

    def set_gap(self, attributes):
        self.work.joinpath("gaps.json").write_text(json.dumps({
            "gaps": [{"id": "L-pilot-child", **attributes}],
        }))

    def verify(self, **kwargs):
        return verify_prepared("lean/File.lean", self.work, self.work, self.work, self.work,
                               self.local, job_id=15, **kwargs)

    def test_child_and_ordinary_lemma_use_elastic(self):
        self.assertEqual(proof_destination(self.work), "elastic")
        self.set_gap({"role": "lemma"})
        self.assertEqual(proof_destination(self.work), "elastic")

    def test_target_refutation_challenge_and_memory_hint_stay_main(self):
        self.assertEqual(proof_destination(self.work, peak_memory_bytes=ELASTIC_MEMORY_BYTES), "main")
        self.assertEqual(proof_destination(self.work, throttled=True), "main")
        self.work.joinpath("task.kind").write_text("refute")
        self.assertEqual(proof_destination(self.work), "main")
        self.work.joinpath("task.kind").write_text("prove")
        self.set_gap({"role": "target"})
        self.assertEqual(proof_destination(self.work), "main")
        self.set_gap({"role": "lemma", "challenge_only": True})
        self.assertEqual(proof_destination(self.work), "main")

    def test_size_limit_stays_elastic_at_the_boundary(self):
        proof = self.work / "proof.lean"
        proof.write_bytes(b" " * ELASTIC_MAX_PROOF)
        self.assertEqual(proof_destination(self.work), "elastic")
        proof.write_bytes(b" " * (ELASTIC_MAX_PROOF + 1))
        self.assertEqual(proof_destination(self.work), "main")

    def test_heartbeats_and_unattested_grh_use_main(self):
        proof = self.work / "proof.lean"
        for limit in ("0", "2_000_001", "/- comment -/ 999"):
            proof.write_text(f"set_option maxHeartbeats {limit} in\n")
            self.assertEqual(proof_destination(self.work), "main")
        proof.write_text("set_option maxHeartbeats 2_000_000 in\n")
        self.assertEqual(proof_destination(self.work), "elastic")
        proof.write_text("import ResearchSupport.GRHSource.Lib\n")
        self.assertEqual(proof_destination(self.work), "main")
        proof.write_text("import Conjectures.Goldbach.Trusted\n")
        self.work.joinpath("base-imports.txt").write_text("ResearchSupport.GRH\n")
        self.assertEqual(proof_destination(self.work), "main")
        self.work.joinpath("base-imports.txt").write_text("Lib.Analytic.Primes\n")
        self.assertEqual(proof_destination(self.work), "main")

    def test_eligible_proof_uses_worker_and_never_runs_locally_on_accept(self):
        with (patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/pilot/ssh"}),
             patch("proof_routing.subprocess.run", return_value=Mock(returncode=0, stdout=b"ready\n")),
             patch("proof_routing.request_for", return_value=b"proof"),
             patch("proof_routing.dispatch", return_value={"status": "accepted", "manifest": {"worker": True}})):
            # Remote execution must not acquire the primary's verification slot.
            self.assertEqual(self.verify(local_slot=object()), {"worker": True})
        self.local.assert_not_called()

    def test_failover_and_terminal_rejection(self):
        with (patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/pilot/ssh"}),
             patch("proof_routing.subprocess.run", return_value=Mock(returncode=0, stdout=b"ready\n")),
             patch("proof_routing.request_for", return_value=b"proof"),
             patch("proof_routing.dispatch", return_value={"status": "resource_limit"}) as remote):
            self.assertEqual(self.verify(), {"local": True})
            self.local.assert_called_once()
            self.local.reset_mock()
            remote.return_value = {"status": "rejected", "reason": "type mismatch"}
            with self.assertRaisesRegex(ProofRejected, "type mismatch"):
                self.verify()
            self.local.assert_not_called()
            remote.side_effect = subprocess.TimeoutExpired("ssh", 5)
            self.assertEqual(self.verify(), {"local": True})
            self.local.assert_called_once()

    def test_unavailable_before_dispatch_uses_main(self):
        with (patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/pilot/ssh"}),
             patch("proof_routing.subprocess.run", side_effect=subprocess.TimeoutExpired("ssh", 5)),
             patch("proof_routing.request_for") as request):
            self.assertEqual(self.verify(), {"local": True})
            request.assert_not_called()

    def test_expired_worker_is_skipped(self):
        with (patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/pilot/ssh",
                                          "GOLDBACH_ELASTIC_ACCEPT_UNTIL": "1"}),
              patch("proof_routing.subprocess.run") as ssh):
            self.assertEqual(self.verify(), {"local": True})
            ssh.assert_not_called()

    def test_hot_switch_applies_to_new_jobs_and_keeps_existing_snapshot(self):
        policy = self.work / "elastic-routing.json"
        replacement = policy.with_suffix(".new")

        def publish(data):
            replacement.write_text(json.dumps(data))
            replacement.replace(policy)

        with (patch("proof_routing.ROUTING_FILE", policy),
             patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/legacy/ssh"}),
             patch("proof_routing.subprocess.run", return_value=Mock(returncode=0, stdout=b"ready\n")),
             patch("proof_routing.request_for", return_value=b"proof"),
             patch("proof_routing.dispatch", return_value={"status": "accepted", "manifest": {"worker": True}}) as remote):
            publish({"enabled": False})
            before_enable = load_routing()
            publish({"enabled": True, "ssh_config": "/pilot/ssh", "accept_until": 4_000_000_000})
            before_disable = load_routing()
            self.assertEqual(self.verify(routing=before_enable), {"local": True})
            self.assertEqual(self.verify(), {"worker": True})

            publish({"enabled": False})
            self.assertEqual(self.verify(routing=before_disable), {"worker": True})
            self.assertEqual(self.verify(), {"local": True})
            self.assertEqual(remote.call_count, 2)

    def test_invalid_live_policy_fails_closed_even_with_legacy_env(self):
        policy = self.work / "elastic-routing.json"
        policy.write_text('{"enabled": true, "ssh_config": "/pilot/ssh"}')
        with (patch("proof_routing.ROUTING_FILE", policy),
             patch.dict("os.environ", {"GOLDBACH_ELASTIC_SSH_CONFIG": "/legacy/ssh"}),
             patch("proof_routing.subprocess.run") as ssh,
             self.assertLogs(level="WARNING")):
            self.assertEqual(self.verify(), {"local": True})
            ssh.assert_not_called()
