import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SLOT=Path(sys.argv[1]).resolve(strict=True)
LOCK=SLOT/'worker.lock' if (SLOT/'controller/elastic_jit_worker.py').is_file() else Path('/opt/goldbach-overflow/runner/worker.lock')
PRIVATE=Path(os.environ["GOLDBACH_WORKER_CONFIG_DIR"])
HEX=re.compile(r'[a-f0-9]{40}')
SHA=re.compile(r'[a-f0-9]{64}')
FIRST_RUNTIME='dd8ef9bf7d267f448b65d88e27dad22842e0d0a728516e7c5cc8938c3afba0c3'
sys.path.insert(0,str(PRIVATE))
from oss_transport import transfer


def fingerprint(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle,'sha256').hexdigest()


def verify(base, manifest):
    assert (base/'PROOF_MERGE_REVISION').read_text().strip()==manifest['proof_merge_revision']
    assert (base/'CATALOGUE_REVISION').read_text().strip()==manifest['catalogue_revision']
    assert all(fingerprint(base/name)==expected for name,expected in manifest['files_sha256'].items())


def install(manifest):
    revision=manifest['proof_merge_revision']; catalogue=manifest['catalogue_revision']
    assert HEX.fullmatch(revision) and HEX.fullmatch(catalogue)
    archive=manifest['objects']; grants=manifest['grants']
    assert set(archive)==set(grants)=={'source','runtime'}
    for name,item in archive.items():
        assert re.fullmatch(fr'maintenance/goldbach-main/proof-bases/published/v1/{name}/[a-f0-9]{{64}}\.tar\.zst',item['key'])
        assert SHA.fullmatch(item['sha256']) and 0<item['size']<15*1024**3
    expected={'PROOF_MERGE_REVISION','CATALOGUE_REVISION','.kernel-replay-base','verified-imports.json',
              'lean/.lake/build/bin/checklemma','lean/lean-toolchain','lean/lake-manifest.json','lean/lakefile.toml'}
    assert set(manifest['files_sha256'])==expected
    active=SLOT/'active-base'
    original=SLOT/'base'
    store=SLOT/'pool-bases'; store.mkdir(mode=0o755,exist_ok=True)
    current=active.resolve(strict=True) if active.is_symlink() else original
    if current!=original and current.parent!=store:
        raise ValueError('Active proof base is outside this worker')
    marker=current.parent/(current.name+'.runtime-sha256')
    old_runtime=marker.read_text().strip() if marker.is_file() else FIRST_RUNTIME if current==original else None
    target=store/(revision+'-'+catalogue)
    if target.is_dir():
        verify(target,manifest)
    else:
        with tempfile.TemporaryDirectory(prefix='stage.',dir=store) as work:
            scratch=Path(work)
            build=scratch/'snapshot';build.mkdir(mode=0o755)
            # The versioned source archive excludes lean/.lake. Hardlink the unchanged read-only runtime.
            for name in ('source','runtime'):
                if name=='runtime' and old_runtime==archive[name]['sha256']:
                    (build/'lean').mkdir(mode=0o755,exist_ok=True)
                    subprocess.run(['cp','-al',str(current/'lean/.lake'),str(build/'lean/.lake')],check=True,timeout=65)
                    continue
                file=scratch/(name+'.tar.zst')
                transfer('get',file,archive[name],grants[name])
                subprocess.run(['tar','--zstd','--no-same-owner','-xf',str(file),'-C',str(build)],check=True,timeout=110)
                file.unlink()
            verify(build,manifest)
            build.rename(target)
        (store/(target.name+'.runtime-sha256')).write_text(archive['runtime']['sha256']+'\n')
    temporary=SLOT/'.active-base.pending'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    os.replace(temporary,active)
    for path in store.iterdir():
        if path!=target and path!=current and re.fullmatch(r'[a-f0-9]{40}-[a-f0-9]{40}',path.name) and path.is_dir():
            shutil.rmtree(path)
            (store/(path.name+'.runtime-sha256')).unlink(missing_ok=True)
    return {'status':'ready','revision':revision,'catalogue':catalogue,'runtime_reused':old_runtime==archive['runtime']['sha256']}


raw=sys.stdin.buffer.read(32_769)
if not 1<=len(raw)<=32768:
    raise ValueError('Invalid proof base manifest request')
with LOCK.open('a') as lease:
    try:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({'status':'busy'}));raise SystemExit
    print(json.dumps(install(json.loads(raw))),flush=True)
