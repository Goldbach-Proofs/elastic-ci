import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import elastic_jit as jit


class FrozenInputs(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.base=self.root/'base'
        self.work=self.root/'work'
        self.tool=self.root/'toolchain'
        self.owner=self.root/'ownership'
        self.dep='Conjectures.Goldbach.Dependency'
        for p in [self.owner, self.tool/'bin/lean',self.tool/'bin/lake',self.tool/'lib/lean/libleanshared.so',
                  self.base/'lean/.lake/build/bin/checklemma',*(self.base/'lean'/x for x in jit.LOCKS),
                  self.base/'lean/ResearchSupport/Defs.lean',self.base/'lean/.lake/build/lib/lean/ResearchSupport/Defs.olean',
                  self.base/'lean'/jit.relative(self.dep).with_suffix('.lean')]:
            p.parent.mkdir(exist_ok=True,parents=True);p.write_bytes(b'trusted')
        config=self.root/'config'
        (config/'runtime-generations').mkdir(parents=True)
        (config/'runtime-generations'/('a'*64)).write_text('b'*64)
        patched=patch.dict(os.environ,ELASTIC_CONFIG=str(config));patched.start();self.addCleanup(patched.stop)
        (self.base/'lean/lean-toolchain').write_text('leanprover/lean4:v4.36.0')
        st=self.base.stat()
        identity=jit.digest(os.fsencode(self.base.resolve())+f':{st.st_dev}:{st.st_ino}'.encode())
        (self.base/'.kernel-replay-base').write_text(identity+' '+'a'*64)
        self.work.mkdir()
        for f in jit.FILES:(self.work/f).write_text('')
        (self.work/'outside-build-order.txt').write_text(self.dep+'\n')
        (self.work/'pr.module').write_text('Conjectures.Goldbach.Leaf')

    def identity(self):
        return jit.binding(1,'a'*32,'b'*64,self.work,jit.l0(self.base,self.tool,self.owner),jit.closure(self.base,self.work))

    def test_unrelated_commit_preserves_signed_inputs(self):
        frozen=self.identity()
        (self.base/'PROOF_MERGE_REVISION').write_text('changed')
        (self.base/'lean/Conjectures/Goldbach/Unrelated.lean').write_text('new')
        self.assertEqual(self.identity(),frozen)

    def test_core_statement_and_implicit_and_explicit_dependencies(self):
        for path in [self.base/'lean/.lake/build/bin/checklemma',self.work/'statement.txt',
                     self.base/'lean/ResearchSupport/Defs.lean',self.base/'lean/Conjectures/Goldbach/Dependency.lean']:
            before=self.identity();path.write_bytes(path.read_bytes()+b'x')
            self.assertNotEqual(before,self.identity())

    def test_fallback_is_limited_to_requested_verified_dependencies(self):
        records=jit.closure(self.base,self.work)['community']
        self.assertEqual(set(jit.direct_sources(self.base,records,[self.dep])),{self.dep})
        with self.assertRaises(ValueError):jit.direct_sources(self.base,records,['unknown'])
        with self.assertRaises(ValueError):jit.direct_sources(self.base,[[self.dep,'0'*64,7]],[self.dep])
        with self.assertRaises(ValueError):jit.direct_sources(self.base,[[self.dep,'0'*64,jit.MAX_DIRECT+1]],[self.dep])

    def test_rejects_oversized_or_unsafe_closures(self):
        for names in [['../outside'],['Conjectures.Goldbach.M'+str(i) for i in range(jit.MAX_MODULES+1)]]:
            (self.work/'outside-build-order.txt').write_text('\n'.join(names))
            with self.assertRaises(ValueError):self.identity()
