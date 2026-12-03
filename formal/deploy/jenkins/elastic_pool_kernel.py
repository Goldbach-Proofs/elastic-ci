import json
import re
import shutil
import signal
import sys
import time
from pathlib import Path

sys.path[:0]=['/opt/goldbach-ci/kproof-shadow','/opt/goldbach-ci/controller']
from kproof_sidecar_service import WarmKProofWorker
from kproof_certificate import PREPARED_FILES
from verdict_manifest import module_path

request=json.load(sys.stdin)
source,target,base,toolchain,ownership=(Path(request[k]) for k in ('work','temp','base','toolchain','ownership'))
for name in PREPARED_FILES:
    shutil.copyfile(source/name,target/name)


def stop(_signal,_frame):
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM,stop)
if request.get('protocol')==2:
    from verify_proof import KProofWorker
    worker=KProofWorker(target/'kernel')
else:
    worker=WarmKProofWorker(target/'kernel')
start=time.monotonic()
try:
    module=(target/'pr.module').read_text().strip()
    manifest=worker.verify_kproof('lean/'+module_path(module),target,base/'lean',toolchain,ownership)
    marker=source/'.elastic-route-job'
    if marker.is_file() and not marker.is_symlink():
        job=marker.read_text().strip()
        if re.fullmatch(r'[1-9][0-9]{0,17}',job):
            data=json.dumps({'job':int(job),'seconds':round(time.monotonic()-start,3)})
            try:
                import syslog
                syslog.openlog('goldbach-elastic-kernel')
                syslog.syslog(syslog.LOG_INFO,data)
            except (ImportError,OSError):
                pass
    print(json.dumps(manifest,separators=(',',':')),flush=True)
finally:
    worker.close()
