"""Content identities for a frozen proof and its guarded, ordered Lean imports."""
import base64
import functools
import hashlib
import json
import os
import re
from pathlib import Path

MAX_MODULES = int(os.environ.get('ELASTIC_MAX_MODULES', '32'))
MAX_DIRECT = int(os.environ.get('ELASTIC_MAX_DIRECT', str(4 * 1024 * 1024)))
MAX_SOURCE = int(os.environ.get('ELASTIC_MAX_SOURCE', str(10 * 1024 * 1024)))
HEX = re.compile('[a-f0-9]{64}')
COMMUNITY = re.compile(r'Conjectures\.[A-Z][A-Za-z0-9]*\.[A-Z][A-Za-z0-9]*')
GRH = re.compile(r'(?:Lib|New)(?:\.[A-Za-z][A-Za-z0-9_]*)+|Main|Statements')
BASE_MODULE = re.compile(r'(?:ResearchSupport|Conjectures)(?:\.[A-Za-z][A-Za-z0-9_]*)+|'+GRH.pattern)
def source_path(name):
    prefix=Path('Migrated/lsernau/grh-lean/grh_show_term/src') if GRH.fullmatch(name) else Path()
    return prefix/relative(name).with_suffix('.lean')
LOCKS = ('lean-toolchain', 'lake-manifest.json', 'lakefile.toml')
FILES = ('proof.lean','statement.txt','pr.module','task.kind','base-imports.txt','outside-build-order.txt')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


@functools.lru_cache(maxsize=2048)
def _file_hash(path, identity):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def file_hash(path):
    info = path.stat()
    return _file_hash(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def l0(base, toolchain, ownership, *, installed=False):
    owner, generation = (base/'.kernel-replay-base').read_text().split()
    if not HEX.fullmatch(owner) or not HEX.fullmatch(generation):
        raise ValueError('invalid runtime provenance')
    if not installed:
        stat = base.stat()
        expected_owner = digest(os.fsencode(base.resolve()) + f':{stat.st_dev}:{stat.st_ino}'.encode())
        if expected_owner != owner:
            raise ValueError('runtime provenance requires a new verified installation')
    if installed:
        record=base.parent/(base.name+'.runtime-sha256')
    else:
        record=Path(os.environ.get('ELASTIC_CONFIG','/etc/goldbach-ci/elastic-pool-jit'))/'runtime-generations'/generation
    runtime=record.read_text().strip()
    if not HEX.fullmatch(runtime):
        raise ValueError('unverified runtime archive')
    lean = base/'lean'
    if (lean/'lean-toolchain').read_text().strip()!='leanprover/lean4:v4.36.0':
        raise ValueError('unsupported Lean installation')
    paths = [lean/name for name in LOCKS]
    paths.extend([lean/'.lake/build/bin/checklemma', toolchain/'bin/lean', toolchain/'bin/lake',
                  toolchain/'lib/lean/libleanshared.so', ownership])
    return digest(encoded([generation, runtime, *map(file_hash,paths)]))


def modules(work, filename, rule, maximum):
    names = (work/filename).read_text().splitlines()
    if len(names)>maximum or len(set(names))!=len(names) or any(not rule.fullmatch(n) for n in names):
        raise ValueError('invalid or oversized guarded closure')
    return names


def relative(module):
    return Path(*module.split('.'))


def base_modules(work):
    # CheckLemma always consults the shared definitions module, including on Mathlib-only submissions.
    return sorted(set(modules(work,'base-imports.txt',BASE_MODULE,2048)) | {'ResearchSupport.Defs'})


def closure(base, work):
    src = base/'lean'
    fixed = {}
    for name in base_modules(work):
        path = relative(name)
        fixed[name] = [file_hash(src/source_path(name)),
                       file_hash(src/'.lake/build/lib/lean'/path.with_suffix('.olean'))]
    community = []
    total = 0
    for name in modules(work,'outside-build-order.txt',COMMUNITY,MAX_MODULES):
        path = src/relative(name).with_suffix('.lean')
        size = path.stat().st_size
        total += size
        if total > MAX_SOURCE:
            raise ValueError('dependency source budget exceeded')
        community.append([name,file_hash(path),size])
    return {'base':fixed,'community':community}


def binding(job, attempt, request_hash, work, l0_hash, imports):
    if not re.fullmatch('[1-9][0-9]{0,17}',str(job)) or not re.fullmatch('[a-f0-9]{32}',attempt):
        raise ValueError('invalid job identity')
    if not all(HEX.fullmatch(h) for h in (request_hash,l0_hash)):
        raise ValueError('invalid request hash')
    return {'protocol':2,'job':str(job),'attempt':attempt,'request_sha256':request_hash,
            'module':(work/'pr.module').read_text().strip(),'source_bytes':(work/'proof.lean').stat().st_size,
            'prepared_sha256':{n:file_hash(work/n) for n in FILES},'l0':l0_hash,'closure':imports,
            'statement_sha256':file_hash(work/'statement.txt')}


def validate_source(blob, record):
    if len(blob)!=record[2] or digest(blob)!=record[1]:
        raise ValueError('dependency source hash conflict')
    return blob


def direct_sources(base, records, missing):
    selected = [r for r in records if r[0] in missing]
    if len(selected)!=len(missing) or sum(r[2] for r in selected)>MAX_DIRECT:
        raise ValueError('direct dependency budget exceeded')
    return {r[0]:base64.b64encode(validate_source(
        (base/'lean'/relative(r[0]).with_suffix('.lean')).read_bytes(),r)).decode() for r in selected}
