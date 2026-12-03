"""Internal OSS transfer of CI-verified GRH kernels and native cache contributions."""
import os
import hashlib
import ipaddress
import json
import socket
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

HOST=(os.environ["GOLDBACH_OSS_BUCKET"] + "." + os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"].removeprefix("https://"))
PREFIX='maintenance/goldbach-main/elastic-jit/v2/'
LIMIT=256*1024**2


def checked(path,record):
    if path.is_symlink() or path.stat().st_size!=record['size']:raise ValueError('artifact size mismatch')
    with path.open('rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest()!=record['sha256']:raise ValueError('artifact content mismatch')


def transfer(path, record, url, method):
    h=record['sha256'];kind=record['kind']
    if kind not in ('kernel','olean','kproof') or len(h)!=64 or any(c not in '0123456789abcdef' for c in h):
        raise ValueError('invalid artifact')
    key=PREFIX+kind+'/'+h+'.'+kind
    u=urlsplit(url)
    if (u.scheme,u.netloc,u.path)!=('https',HOST,'/'+key) or not 0<record['size']<=LIMIT:
        raise ValueError('invalid internal grant')
    ip=socket.gethostbyname(HOST)
    if not any(ipaddress.ip_address(ip) in ipaddress.ip_network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16','100.64.0.0/10')):
        raise ValueError('external OSS peer')
    args=['curl','-q','--noproxy','*','--silent','--fail','--proto','=https','--resolve',HOST+':443:'+ip,
          '--connect-timeout','4','--max-time','28','--config','-','-w','%{http_code} %{remote_ip}']
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        if method=='PUT':
            checked(path,record);args+=['--upload-file',str(path),'-o','/dev/null']
        elif method=='GET':args+=['--max-filesize',str(record['size']),'-o',tmp.name]
        else:raise ValueError('invalid transfer')
        result=subprocess.run(args,input='url = '+json.dumps(url)+'\n',capture_output=True,text=True,timeout=32)
        if result.returncode or result.stdout.split()!=['200',ip]:raise OSError('internal OSS transfer failed')
        if method=='GET':
            import os
            temp=Path(tmp.name);checked(temp,record);temp.chmod(0o444)
            try:os.link(temp,path)
            except FileExistsError:checked(path,record)
