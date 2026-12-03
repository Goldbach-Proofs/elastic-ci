import json
import re
import sys
from pathlib import Path

sys.path.insert(0,'/opt/goldbach-ci/elastic-pool/native-worker')
from overflow_worker import request_for
work,base,toolchain,ownership=map(Path,sys.argv[1:5])
job=sys.argv[5]
assert re.fullmatch(r'[1-9][0-9]{0,17}',job)
request=request_for(job,work,base,toolchain,ownership,cache_plan=json.load(sys.stdin))
(work/'.elastic-route-job').write_text(job)
d=json.loads(request)
d['snapshot']=[(base/name).read_text().strip() for name in ('PROOF_MERGE_REVISION','CATALOGUE_REVISION')]
sys.stdout.buffer.write(json.dumps(d,sort_keys=True,separators=(',',':')).encode())
