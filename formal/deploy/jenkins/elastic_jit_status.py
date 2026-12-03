"""Validate the CI-only heartbeat before publishing public worker availability."""
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

PAGE=Path('/var/lib/ai4s-client/ci-status/status.json')
LIMIT=32768


def publish(data):
    now=int(time.time())
    if not isinstance(data['time'],int) or abs(now-data['time'])>180:
        raise ValueError('stale report')
    known={'ready','unreachable','l0_mismatch','syncing','cpu_hold'}
    source=data['nodes']
    if set(source)!={f'worker-{i}' for i in range(1,7)}:raise ValueError('invalid fleet')
    nodes=[]
    for name,item in sorted(source.items()):
        state=item['status']
        if state not in known:raise ValueError('unknown worker status')
        node={'name':name,'region':'杭州','cpu':4,'memory':16,
              'state':'check' if state=='unreachable' else 'running','sync':state,'note':'',
              'observedAt':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(data['time']))}
        for k in ('jobs24','shadow24'):
            val=item.get(k)
            if val is not None and (type(val)!=int or not 0<=val<=1000000):raise ValueError('invalid count')
            node[k]=val
        h=item.get('l0','')
        if h and not re.fullmatch('[a-f0-9]{64}',h):raise ValueError('invalid runtime')
        node['l0']=h[:12] or None
        node['note']={'ready':'静态底座一致，可接单','unreachable':'节点心跳失败','l0_mismatch':'静态底座需要更新','syncing':'正在同步底座','cpu_hold':'CPU 筛选暂缓派单，实例保留运行'}[state]
        issue=item.get('alarm')
        if issue in ('oss_degraded','direct_delta','fallback'):
            node['alarm']={'oss_degraded':'最近一次同步遇到 OSS 错误','direct_delta':'最近一次同步使用小增量直连','fallback':'最近一次证书处理回退主 CI'}[issue]
        for key in ('single_mib_s','multi_mib_s'):
            v=item.get(key)
            if type(v) in (int,float) and 0<v<100000:node[key]=v
        nodes.append(node)
    if data['oss'] not in ('publisher_healthy','publish_failed'):raise ValueError('invalid publisher state')
    with PAGE.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        old=json.loads(PAGE.read_text())
        old.update(nodes=nodes,observedAt=nodes[0]['observedAt'],oss=data['oss'],jit=True,routed=data.get('routed') is True,idleAlarm=data.get('idle_alarm') is True)
        with tempfile.NamedTemporaryFile(dir=PAGE.parent,delete=False,mode='w') as f:
            json.dump(old,f,ensure_ascii=False);f.flush();os.fsync(f.fileno());os.fchmod(f.fileno(),0o644)
        os.replace(f.name,PAGE)


if __name__=='__main__':
    raw=sys.stdin.buffer.read(LIMIT+1)
    if len(raw)>LIMIT:raise ValueError('size limit')
    publish(json.loads(raw))
    print('ok')
