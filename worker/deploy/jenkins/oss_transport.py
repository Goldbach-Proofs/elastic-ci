import os
import concurrent.futures
import hashlib
import ipaddress
import json
import re
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

HOST = (os.environ["GOLDBACH_OSS_BUCKET"] + "." + os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"].removeprefix("https://"))
NETWORKS = tuple(map(ipaddress.ip_network, ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','100.64.0.0/10')))
OBJECT = re.compile(r'[a-f0-9]{64}\.(?:olean|kproof)')


def transfer(action, file, record, url):
    target = urlsplit(url)
    if (target.scheme, target.netloc, target.path) != ('https', HOST, '/' + record['key']) or target.fragment:
        raise ValueError('unexpected_oss_endpoint_or_key')
    addresses = sorted({e[4][0] for e in socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)})
    if not addresses or not all(any(ipaddress.ip_address(a) in n for n in NETWORKS) for a in addresses):
        raise ValueError('oss_dns_not_internal')
    peer = addresses[0]
    args = ['curl', '-q', '--silent', '--fail', '--noproxy', '*', '--proto', '=https',
            '--connect-timeout', '6', '--max-time', '210', '--resolve', f'{HOST}:443:{peer}',
            '--config', '-', '--write-out', '%{http_code} %{remote_ip} %{time_total}\n']
    path = file if action == 'put' else file.with_name(file.name+'.partial')
    if action == 'put':
        verify(file, record)
        args += ['--upload-file', str(file), '--output', '/dev/null']
    else:
        args += ['--max-filesize', str(record['size']), '--output', str(path)]
    try:
        out = subprocess.run(args, input='url = '+json.dumps(url)+'\n', text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=220)
        code, remote, secs = out.stdout.strip().split()
        if out.returncode or code != '200' or remote != peer:
            raise ValueError(f'oss_http_{code}_curl_{out.returncode}')
        if action == 'get':
            verify(path, record)
            path.chmod(0o444)
            path.replace(file)
        return {'name':file.name,'size':record['size'],'seconds':float(secs),'internal':True}
    finally:
        if action == 'get':
            path.unlink(missing_ok=True)


def verify(path, record):
    if path.is_symlink() or path.stat().st_size != record['size']:
        raise ValueError('oss_size_mismatch')
    with path.open('rb') as handle:
        digest = hashlib.file_digest(handle, 'sha256').hexdigest()
    if digest != record['sha256']:
        raise ValueError('oss_sha256_mismatch')


def batch(action, root, records):
    def run(record):
        if not OBJECT.fullmatch(record['name']):
            raise ValueError('invalid_cache_name')
        try:
            return transfer(action, root/record['name'], record, record['url'])
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return {'name':record['name'],'error':exc.args[0] if type(exc) is ValueError else type(exc).__name__}
    start = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(run, records))
    return {'elapsed_seconds':round(time.monotonic()-start,3),'objects':result}
