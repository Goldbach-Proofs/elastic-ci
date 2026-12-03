import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CI=Path('/opt/goldbach-ci')
SEC=Path('/etc/goldbach-ci/elastic-pool')
STATE=Path('/var/lib/goldbach-ci-elastic-pool')
REGISTRY=json.loads((SEC/'nodes.json').read_text())


def ssh(name,action,data=None,seconds=16):
    cmd=['/usr/bin/ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],name,action]
    p=subprocess.run(cmd,input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=seconds)
    if p.returncode or len(p.stdout)>16_384:
        raise RuntimeError(action+' failed')
    return json.loads(p.stdout)


def current_manifest():
    cmd=['/usr/bin/ssh','-T','-F','/dev/null','-i',os.environ["GOLDBACH_BASE_READER_IDENTITY"],'-oBatchMode=yes',
         '-oIdentitiesOnly=yes','-oStrictHostKeyChecking=yes','-oConnectTimeout=8',
         '-oUserKnownHostsFile=' + os.environ["GOLDBACH_SSH_KNOWN_HOSTS"],os.environ["GOLDBACH_SIGNER_DESTINATION"]]
    raw=subprocess.check_output(cmd,input=b'{"action":"latest-with-read-grants"}',timeout=23,stderr=subprocess.DEVNULL)
    assert len(raw)<=32768
    offer=json.loads(raw)
    revision=offer['proof_merge_revision']; assert re.fullmatch(r'[a-f0-9]{40}',revision)
    roots=CI/'proof-bases'
    for path in roots.glob(revision+'-stage-*'):
        if ((path/'PROOF_MERGE_REVISION').read_text().strip()==revision and
                (path/'CATALOGUE_REVISION').read_text().strip()==offer['catalogue_revision']):
            for name,value in offer['files_sha256'].items():
                with (path/name).open('rb') as f: assert hashlib.file_digest(f,'sha256').hexdigest()==value
            break
    else:
        raise ValueError('Published base is not an available trusted snapshot')
    return offer


def save(path,data):
    fd,raw=tempfile.mkstemp(dir=STATE)
    try:
        with os.fdopen(fd,'w') as file:
            json.dump(data,file,sort_keys=True);file.flush();os.fsync(file.fileno())
        os.replace(raw,path)
    finally:
        Path(raw).unlink(missing_ok=True)


def sync(name,payload,offer):
    expected=offer['proof_merge_revision']
    try:
        first=ssh(name,'ready')
        assert first['worker']==name and first['instance']==REGISTRY[name]['instance']
        if first['revision']==expected and first.get('catalogue')==offer['catalogue_revision']:
            return dict(first,status='ready',seen=int(time.time()))
        result=ssh(name,'sync',payload,seconds=240)
        if result['status']=='ready':
            again=ssh(name,'ready')
            assert again['worker']==name and again['instance']==REGISTRY[name]['instance'] and again['revision']==expected and again.get('catalogue')==offer['catalogue_revision']
            return dict(again,status='ready',runtime_reused=result.get('runtime_reused'),seen=int(time.time()))
        return dict(first,status=result['status'],seen=int(time.time()))
    except (OSError,ValueError,KeyError,subprocess.SubprocessError,RuntimeError,AssertionError) as error:
        return {'status':'unavailable','reason':type(error).__name__,'seen':int(time.time())}


def main():
    STATE.mkdir(mode=0o700,exist_ok=True)
    offer=current_manifest()
    contents=json.dumps(offer,separators=(',',':')).encode()
    selected=[name for name,item in REGISTRY.items() if not item['expires'] or item['expires']>time.time()+150]
    with ThreadPoolExecutor(max_workers=len(REGISTRY)) as pool:
        waits={name:pool.submit(sync,name,contents,offer) for name in selected}
        results={name:future.result() for name,future in waits.items()}
    result={'revision':offer['proof_merge_revision'],'started':int(time.time()),'nodes':results}
    save(STATE/'ready.json',result)
    print(json.dumps(result),flush=True)


if __name__=='__main__':
    main()
