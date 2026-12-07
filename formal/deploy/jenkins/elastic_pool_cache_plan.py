import os
import ast
import json
import sys
from pathlib import Path

sys.path.insert(0,'/opt/goldbach-ci/cache-pool')
from goldbach_cache_pool import BUCKET, ENDPOINT, plan, plan_native
from publish_proof_base import SignedOssStorage

config = Path('/etc/goldbach-ci')
signer = SignedOssStorage(os.environ["GOLDBACH_SIGNER_DESTINATION"],Path(os.environ["GOLDBACH_CACHE_SIGNER_IDENTITY"]),Path(os.environ["GOLDBACH_SSH_KNOWN_HOSTS"]),BUCKET,ENDPOINT)
controller=Path('/opt/goldbach-ci/controller/verify_proof.py')
constants={}
for node in ast.parse(controller.read_text()).body:
    if (isinstance(node,ast.Assign) and isinstance(node.targets[0],ast.Name)
            and node.targets[0].id in ('IMAGE','PROOF_CPUS')):
        constants[node.targets[0].id]=ast.literal_eval(node.value)
request=json.load(sys.stdin)
prepared,base,toolchain=(Path(request[k]) for k in ('work','base','toolchain'))
if request.get('offline'):
    class ReceiptIndex:
        def request(self, action, prefix, *, records):
            return [None]*len(records)
    signer=ReceiptIndex()
if request.get('schema') == 2 or 'cpus' in request:
    value=plan_native(Path('/var/lib/goldbach-ci-cache-mirror'),signer,base,prepared,toolchain,
                      cpus=int(request.get('cpus', 8)))
else:
    value=plan(Path('/var/lib/goldbach-ci-cache-mirror'),signer,base,prepared,toolchain,
               image=constants['IMAGE'],threads=constants['PROOF_CPUS'])
print(json.dumps(value,separators=(',',':')))
