import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assemble import assemble
from verify_proof import ProofCompileRejected, ProofRejected


class AssemblyImportTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = self.work / "base"
        self.module = "Conjectures.Goldbach.Example"
        file = self.base / "lean/Conjectures/Goldbach/Example.lean"
        file.parent.mkdir(parents=True)
        fixture = b"theorem Conjectures.Goldbach.Example : True := trivial\n"
        file.write_bytes(fixture)
        self.plan = {"parent": "gap", "run": 1, "statement": "True",
                     "proof": {"module": self.module, "sha256": hashlib.sha256(fixture).hexdigest()}}
        self.enterContext(patch("assemble.os.chown"))
        self.enterContext(patch("assemble.guard"))

    def test_replays_with_the_certified_imports_first(self):
        with patch("assemble.verify", return_value={}) as verify:
            result = assemble(self.plan, self.base, self.work, self.work, self.work)
        verify.assert_called_once()
        self.assertTrue(result["source"].startswith(f"import {self.module}\n"))

    def test_expands_imports_for_compilation_errors_only(self):
        with patch("assemble.verify", side_effect=[ProofCompileRejected("compile error"), {}]) as verify:
            result = assemble(self.plan, self.base, self.work, self.work, self.work)
        self.assertTrue(result["source"].startswith(f"import Mathlib\nimport {self.module}\n"))
        self.assertNotEqual(verify.call_args_list[0].args[1], verify.call_args_list[1].args[1])
        with patch("assemble.verify", side_effect=ProofRejected("kernel rejection")) as verify:
            with self.assertRaisesRegex(ProofRejected, "kernel rejection"):
                assemble(self.plan, self.base, self.work, self.work, self.work)
        verify.assert_called_once()
