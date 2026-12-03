"""Stage bounded source blobs and sign internal-only, content-addressed GETs."""
import os
import base64
import datetime
import hashlib
import json
import sys

import alibabacloud_oss_v2 as oss

BUCKET = os.environ["GOLDBACH_OSS_BUCKET"]
PREFIX = 'maintenance/goldbach-main/elastic-jit/v2/source/'


def service_error(exc):
    while not hasattr(exc, 'status_code') and (exc.__cause__ or exc.__context__):
        exc=exc.__cause__ or exc.__context__
    return exc


def stage():
    raw = sys.stdin.buffer.read(6*1024**2)
    blobs = json.loads(raw)
    if not isinstance(blobs,dict) or len(blobs)>16:
        raise ValueError('invalid source batch')
    credentials = json.load(open(os.environ["GOLDBACH_OSS_CREDENTIAL_FILE"]))
    conf = oss.config.load_default()
    conf.region = os.environ["GOLDBACH_OSS_REGION"]
    conf.retry_max_attempts = 1
    conf.connect_timeout = 3
    conf.readwrite_timeout = 4
    conf.credentials_provider = oss.credentials.StaticCredentialsProvider(credentials['access_key_id'],credentials['access_key_secret'])
    conf.endpoint = os.environ["GOLDBACH_OSS_PUBLIC_ENDPOINT"]
    writer = oss.Client(conf)
    conf.endpoint = os.environ["GOLDBACH_OSS_INTERNAL_ENDPOINT"]
    reader = oss.Client(conf)
    if blobs.get('action')=='artifact':
        import re
        h=blobs['sha256'];kind=blobs['kind'];size=blobs['size']
        if not re.fullmatch(r'[0-9a-f]{64}',h) or kind not in ('olean','kproof','kernel') or type(size)!=int or not 0<size<=256*1024**2:
            raise ValueError('invalid artifact descriptor')
        key='maintenance/goldbach-main/elastic-jit/v2/'+kind+'/'+h+'.'+kind
        out={}
        try:
            head=writer.head_object(oss.HeadObjectRequest(bucket=BUCKET,key=key))
            if head.content_length!=size:raise ValueError('stored artifact size mismatch')
            version=head.version_id
        except Exception as exc:
            if getattr(service_error(exc),'status_code',0)!=404:raise
            version=None
            put=reader.presign(oss.PutObjectRequest(bucket=BUCKET,key=key),expires=datetime.timedelta(minutes=5))
            out['put']=put.url
        out['get']=reader.presign(oss.GetObjectRequest(bucket=BUCKET,key=key,version_id=version),expires=datetime.timedelta(minutes=5)).url
        return out
    grants = {}
    total = 0
    for digest, value in blobs.items():
        content = base64.b64decode(value,validate=True)
        total += len(content)
        if total>4*1024**2 or hashlib.sha256(content).hexdigest()!=digest:
            raise ValueError('invalid source blob')
        key = PREFIX+digest+'.lean'
        try:
            head=writer.head_object(oss.HeadObjectRequest(bucket=BUCKET,key=key))
            version=head.version_id
        except Exception as exc:
            if getattr(service_error(exc),'status_code',0)!=404:
                raise
            version=writer.put_object(oss.PutObjectRequest(bucket=BUCKET,key=key,body=content)).version_id
        request=oss.GetObjectRequest(bucket=BUCKET,key=key,version_id=version)
        grants[digest]=reader.presign(request,expires=datetime.timedelta(minutes=8)).url
    return grants


if __name__=='__main__':
    try:
        print(json.dumps({'grants':stage()}))
    except Exception as exc:
        print(json.dumps({'error':getattr(service_error(exc),'code',None) or type(exc).__name__}))
