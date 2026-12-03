"""Enroll an immutable runtime generation only after matching its published CI snapshot."""
import json
import os
import re
import tempfile
from pathlib import Path
import elastic_pool as pool
import elastic_jit as jit

def attest(base):
    marker=(base/'.kernel-replay-base').read_text().split()
    if len(marker)!=2 or not jit.HEX.fullmatch(marker[1]):raise ValueError('invalid generation')
    folder=pool.CONFIG/'runtime-generations';folder.mkdir(mode=0o700,exist_ok=True)
    path=folder/marker[1]
    if path.exists():return
    command=['ssh','-T','-F','/dev/null','-oBatchMode=yes','-oIdentitiesOnly=yes','-oStrictHostKeyChecking=yes',
             '-oConnectTimeout=4','-oUserKnownHostsFile=' + os.environ["GOLDBACH_SSH_KNOWN_HOSTS"],
             '-i',os.environ["GOLDBACH_BASE_READER_IDENTITY"],os.environ["GOLDBACH_SIGNER_DESTINATION"]]
    reply=json.loads(pool.capture(command,b'{"action":"latest-with-read-grants"}',18,32768))
    rev=reply['proof_merge_revision']
    if not re.fullmatch('[a-f0-9]{40}',rev):raise ValueError('invalid published revision')
    hashes=reply['files_sha256']
    required={'PROOF_MERGE_REVISION','CATALOGUE_REVISION','verified-imports.json','.kernel-replay-base',
              'lean/.lake/build/bin/checklemma',*('lean/'+n for n in jit.LOCKS)}
    runtime=reply['objects']['runtime']['sha256']
    if set(hashes)!=required or not jit.HEX.fullmatch(runtime):raise ValueError('invalid published runtime')
    for snapshot in base.parent.glob(rev+'-stage-*'):
        if (snapshot/'.kernel-replay-base').read_text().split()[-1]!=marker[1]:continue
        if any(jit.file_hash(snapshot/n)!=h for n,h in hashes.items()):continue
        with tempfile.NamedTemporaryFile(mode='w',dir=folder,delete=False) as f:
            f.write(runtime);f.flush();os.fsync(f.fileno())
        try:
            try:os.link(f.name,path)
            except FileExistsError:
                if path.read_text()!=runtime:raise ValueError('runtime generation conflict')
        finally:Path(f.name).unlink(missing_ok=True)
        return
    raise ValueError('published runtime is not the trusted generation')
