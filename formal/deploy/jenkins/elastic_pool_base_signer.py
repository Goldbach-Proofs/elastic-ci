import os
import datetime
import json
import re
import sys
from urllib.parse import urlsplit

import alibabacloud_oss_v2 as oss

BUCKET=os.environ["GOLDBACH_OSS_BUCKET"]
DOMAIN=os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"].removeprefix("https://")
PREFIX='maintenance/goldbach-main/proof-bases/published/v1/'


def main():
    raw=sys.stdin.buffer.read(1025)
    if len(raw)>1024 or json.loads(raw)!={'action':'latest-with-read-grants'}:
        raise ValueError('Unsupported elastic base request')
    with open(os.environ["GOLDBACH_OSS_CREDENTIAL_FILE"]) as f:
        secret=json.load(f)
    conf=oss.config.load_default()
    conf.region=os.environ["GOLDBACH_OSS_REGION"]
    conf.credentials_provider=oss.credentials.StaticCredentialsProvider(secret['access_key_id'],secret['access_key_secret'])
    conf.endpoint=os.environ["GOLDBACH_OSS_PUBLIC_ENDPOINT"]
    control=oss.Client(conf)
    result=control.get_object(oss.GetObjectRequest(bucket=BUCKET,key=PREFIX+'latest.json'))
    assert 0 < result.content_length <= 65536
    with result.body as stream:
        data=stream.read()
    assert len(data)<=65536
    doc=json.loads(data)
    assert doc['schema']==1 and set(doc['objects'])=={'source','runtime'}
    assert all(re.fullmatch(r'[a-f0-9]{40}',doc[k]) for k in ('proof_merge_revision','catalogue_revision'))
    conf.endpoint='https://'+DOMAIN
    reader=oss.Client(conf)
    grants={}
    for kind, item in doc['objects'].items():
        key=item['key']
        assert re.fullmatch(re.escape(PREFIX)+kind+r'/[a-f0-9]{64}\.tar\.zst',key)
        assert isinstance(item['version_id'],str) and 1<=len(item['version_id'])<=128
        request=oss.GetObjectRequest(bucket=BUCKET,key=key,version_id=item['version_id'])
        reply=reader.presign(request,expires=datetime.timedelta(minutes=8))
        parsed=urlsplit(reply.url)
        assert not reply.signed_headers and parsed.netloc==BUCKET+'.'+DOMAIN and parsed.path=='/'+key
        grants[kind]=reply.url
    ready={k:doc[k] for k in ('proof_merge_revision','catalogue_revision','files_sha256','objects')}
    ready['grants']=grants
    print(json.dumps(ready,separators=(',',':')))


if __name__=='__main__':
    main()
