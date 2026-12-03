"""Asynchronously publish node-built artifacts by content hash, after verified replay."""
import fcntl
import json
import os
import re
import tempfile
from pathlib import Path

import elastic_pool as pool
from elastic_jit_dispatch import sign


def enqueue(node,job,attempt,artifacts):
    if not pool.NODE.fullmatch(node) or not re.fullmatch('[a-f0-9]{32}',attempt) or len(artifacts)>17:
        raise ValueError('invalid cache receipt')
    for item in artifacts:
        kind=item['kind']
        if kind not in ('olean','kproof') or not re.fullmatch('[a-f0-9]{64}\\.'+kind,item['name']) or not re.fullmatch('[a-f0-9]{64}',item['sha256']) or not 0<item['size']<=64*1024**2:
            raise ValueError('invalid returned artifact')
    folder=pool.STATE/'returns';folder.mkdir(mode=0o700,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w',dir=folder,delete=False) as out:
        json.dump({'node':node,'items':artifacts},out);out.flush();os.fsync(out.fileno())
    os.replace(out.name,folder/f'{job}-{attempt}.pending')


def main():
    folder=pool.STATE/'returns'
    if not folder.exists():return
    with (folder/'worker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for path in sorted(folder.glob('*.pending'))[:4]:
            data=pool.read_state(path);stored=0;evicted=0
            for item in data['items']:
                req={k:item[k] for k in ('kind','sha256','size')}
                grants=sign(dict(action='artifact',**req))
                if 'put' in grants:
                    cmd=['ssh','-T','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],data['node'],'return-cache']
                    body=json.dumps(dict(item,grant=grants['put'])).encode()
                    reply=json.loads(pool.capture(cmd,body,36,4096))
                    if reply['status']=='evicted':evicted+=1;continue
                    if reply['status']!='stored' or 'put' in sign(dict(action='artifact',**req)):
                        raise ValueError('cache upload unconfirmed')
                stored+=1
            path.rename(path.with_suffix('.done'))
            print(json.dumps(dict(worker=data['node'],stored=stored,evicted=evicted)),flush=True)


if __name__=='__main__':main()
