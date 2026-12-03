"""Refresh a changed immutable L0 over Hangzhou OSS, outside the heartbeat loop."""
import os
import concurrent.futures
import json
import subprocess
from pathlib import Path
import elastic_pool as pool


def main():
    ready=pool.read_state(pool.STATE/'ready.json')
    stale=[n for n,s in ready['nodes'].items() if s['status']=='l0_mismatch']
    if not stale:return
    # A valid existing immutable runtime can continue serving jobs with its matching core
    # while OSS is unavailable. Only L0 changes enter this large-transfer recovery path.
    conf=Path('/etc/goldbach-ci')
    ssh=['ssh','-T','-F','/dev/null','-oBatchMode=yes','-oIdentitiesOnly=yes','-oStrictHostKeyChecking=yes',
         '-oConnectTimeout=5','-oUserKnownHostsFile=' + os.environ["GOLDBACH_SSH_KNOWN_HOSTS"],
         '-i',os.environ["GOLDBACH_BASE_READER_IDENTITY"],os.environ["GOLDBACH_SIGNER_DESTINATION"]]
    manifest=pool.capture(ssh,b'{"action":"latest-with-read-grants"}',18,32768)
    def refresh(node):
        result=pool.capture(['ssh','-F',os.environ["GOLDBACH_NODES_SSH_CONFIG"],node,'sync'],manifest,245,4096)
        print(node,json.loads(result)['status'],flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(refresh,stale))


if __name__=='__main__':main()
