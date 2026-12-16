"""Hash-sealed question sets, not encryption or proof of independent authorship."""
from pathlib import Path
from datetime import datetime,timezone
from datetime import date
from importlib.metadata import version,PackageNotFoundError
import platform
import argparse
import hashlib
import json
import re


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def _recorded_protocol_hash(receipt):
    recorded = receipt.get('protocol_sha256') if isinstance(receipt, dict) else None
    if not isinstance(recorded, str) or not re.fullmatch(r'[0-9a-f]{64}', recorded):
        raise ValueError('Receipt requires a valid protocol_sha256')
    return recorded


def protocol_hash(receipt=None, *, allow_historical_datasets=False):
    recorded = _recorded_protocol_hash(receipt)
    if allow_historical_datasets is True:
        protocol_manifest(receipt, allow_historical_datasets=True)
    return recorded


def protocol_manifest(receipt=None, *, allow_historical_datasets=False):
    if allow_historical_datasets is not True:
        raise ValueError('Historical protocol manifest requires explicit authorization')
    recorded = _recorded_protocol_hash(receipt)
    manifest = _protocol_manifest(include_historical_datasets=True)
    if digest(manifest) != recorded:
        raise ValueError('Historical protocol hash does not match receipt')
    return manifest


def require_dataset_access(path, *, allow_historical_datasets=False):
    holdout = Path(__file__).resolve().parents[1] / 'eval/dataset/holdout.jsonl'
    candidate = Path(path)
    if allow_historical_datasets is not True and (
        candidate.resolve() == holdout.resolve()
        or (candidate.is_file() and holdout.is_file() and candidate.samefile(holdout))
    ):
        raise ValueError('Historical holdout requires explicit authorization')


def step5_protocol_manifest():
    return _protocol_manifest(include_historical_datasets=False)


def _protocol_manifest(*, include_historical_datasets):
    root=Path(__file__).resolve().parents[1]
    paths=[]
    for directory in ('agent','metrics','warehouse','governance','eval','simulator','scripts','tests'):
        paths.extend(p for p in (root/directory).rglob('*') if p.is_file()
                     and p.suffix in ('.py','.sql')
                     and not any(part in ('reports','__pycache__','dataset') for part in p.relative_to(root).parts))
    for directory in ('infra','metrics','eval/protocols','docs/knowledge'):
        paths.extend(p for p in (root/directory).rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc')
    for name in ('requirements-tested.txt','requirements-knowledge.txt','pyproject.toml'):
        paths.append(root/name)
    if include_historical_datasets:
        for name in ('eval/dataset/dev.jsonl','eval/dataset/holdout.jsonl','eval/dataset/m20/dev.jsonl'):
            paths.append(root/name)
    manifest={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(set(paths))}
    manifest['$runtime_versions']=digest(runtime_versions())
    return manifest


def runtime_versions():
    packages={}
    for name in ('sqlglot','duckdb','pyarrow','pandas','faiss-cpu','fastapi','pydantic','PyYAML','jsonschema','qdrant-client','portalocker','httpx'):
        try:packages[name]=version(name)
        except PackageNotFoundError:packages[name]=None
    return dict(python=platform.python_version(),packages=packages)


def validate_labels(records,paired=True,asof=None):
    from metrics.catalog import catalog
    if not records:raise ValueError('Empty question set')
    for case in records:
        allowed_fields={'id','question','identity','split','difficulty','expected_behavior','expected_metric','expected_dimension','start','end','answer_source','turns'}
        if not isinstance(case,dict) or set(case)-allowed_fields:raise ValueError('Unexpected case/answer payload')
        if not isinstance(case.get('id'),str) or not case['id'] or not isinstance(case.get('question'),str) or not case['question'].strip() or len(case['question'])>2000:
            raise ValueError('Invalid case id or question')
        if case.get('identity') not in ('admin','finance','content','ads'):raise ValueError('Invalid identity')
        if paired and case['identity'] not in ('admin','finance'):raise ValueError('Paired A_sql identity is not eligible')
        turns=case.get('turns',[])
        if not isinstance(turns,list) or any(not isinstance(t,str) or not t.strip() or len(t)>2000 for t in turns):raise ValueError('Invalid prior turns')
        if case.get('expected_behavior') not in ('answer','clarify','refuse'):raise ValueError('Invalid behavior')
        if case['expected_behavior']!='answer':continue
        metric=case.get('expected_metric');dimension=case.get('expected_dimension')
        if not isinstance(metric,str) or metric not in catalog:raise ValueError('Unknown expected metric')
        allowed={{'channel':'install_channel','campaign':'install_campaign'}.get(d,d) for d in catalog[metric]['dimensions_allowed']}
        if dimension not in (None,'dt','install_channel','install_campaign') or dimension is not None and dimension not in allowed:raise ValueError('Invalid expected dimension')
        if 'expected_dimension' not in case:raise ValueError('Expected dimension must be explicit')
        a,b=case.get('start'),case.get('end')
        if not isinstance(a,str) or not isinstance(b,str) or date.fromisoformat(a).isoformat()!=a or date.fromisoformat(b).isoformat()!=b or a>b:
            raise ValueError('Invalid expected dates')
        if asof is not None and b>asof:raise ValueError('Answer labels exceed published snapshot')


def seal(source,output,author,protocol,*,allow_historical_datasets=False):
    if allow_historical_datasets is not True:
        raise ValueError('Sealing requires explicit authorization for historical deduplication')
    output=Path(output)
    if output.exists():raise ValueError('Never overwrite an existing seal')
    records=[json.loads(line) for line in Path(source).read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    if not records:raise ValueError('Empty sealed set')
    validate_labels(records)
    normalize=lambda q:re.sub(r'\s+','',q).casefold()
    root=Path(__file__).resolve().parent/'dataset'
    known=set()
    for name in ['dev.jsonl','holdout.jsonl','m20/dev.jsonl']:
        for line in (root/name).read_text(encoding='utf-8').splitlines():
            if line.strip():known.add(normalize(json.loads(line)['question']))
    ids=set();questions=set()
    allowed={'id','question','identity','split','difficulty','expected_behavior','expected_metric',
             'expected_dimension','start','end','answer_source','turns'}
    for case in records:
        if set(case)-allowed:raise ValueError('Unexpected answer payload: store no model-generated numeric gold')
        if not isinstance(case.get('id'),str) or not case['id'] or not isinstance(case.get('question'),str) or not 1<=len(case['question'])<=2000:
            raise ValueError('Invalid case id or question')
        turns=case.get('turns',[])
        if not isinstance(turns,list) or any(not isinstance(t,str) or not 1<=len(t)<=2000 for t in turns):
            raise ValueError('Invalid prior turns')
        if case['id'] in ids or normalize(case['question']) in questions|known:
            raise ValueError('Duplicate or previously exposed question')
        if case['identity'] not in ('admin','finance','content','ads'):raise ValueError('Invalid identity')
        if case['expected_behavior'] not in ('answer','clarify','refuse'):raise ValueError('Invalid behavior')
        if case['expected_behavior']=='answer' and not all(k in case for k in ('expected_metric','start','end','expected_dimension')):
            raise ValueError('Missing independently interpretable answer labels')
        ids.add(case['id']);questions.add(normalize(case['question']))
    envelope=dict(version=1,author=author,created_at=datetime.now(timezone.utc).isoformat(),
                  protocol_sha256=protocol,dataset_sha256=digest(records),cases=len(records),records=records,
                  boundaries=['Hash seal detects changes, not semantic leakage or unauthorized access.',
                              'Author identity and independent blinding are declarations, not certified.',
                              'Numeric gold must be computed from DWD before any Agent call.'])
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x',encoding='utf-8') as stream:json.dump(envelope,stream,ensure_ascii=False,indent=2)
    return {k:envelope[k] for k in ('author','created_at','protocol_sha256','dataset_sha256','cases')}


def load_seal(path,protocol,use_log=None):
    require_dataset_access(path)
    envelope=json.loads(Path(path).read_text(encoding='utf-8'))
    if envelope['protocol_sha256']!=protocol or envelope['dataset_sha256']!=digest(envelope['records']):
        raise ValueError('Sealed protocol or dataset changed')
    if envelope['cases']!=len(envelope['records']):raise ValueError('Invalid sealed count')
    validate_labels(envelope['records'])
    if use_log is not None:
        path=Path(use_log);path.parent.mkdir(parents=True,exist_ok=True)
        with path.open('x',encoding='utf-8') as stream:
            json.dump(dict(dataset_sha256=envelope['dataset_sha256'],protocol_sha256=protocol,
                           started_at=datetime.now(timezone.utc).isoformat(),note='Consumed even if run fails; no silent retry'),stream)
    return envelope


def audit_directory():
    config=json.loads((Path(__file__).parent/'protocols/m20_v1.json').read_text(encoding='utf-8'))
    return Path(__file__).resolve().parents[1]/config['sealed_registry_dir']


def seal_metadata(envelope):
    return {k:envelope[k] for k in ('author','created_at','protocol_sha256','dataset_sha256','cases')}


def register_seal(path,protocol):
    envelope=load_seal(path,protocol);directory=audit_directory();directory.mkdir(parents=True,exist_ok=True)
    with (directory/('sealed_'+envelope['dataset_sha256']+'.json')).open('x',encoding='utf-8') as stream:
        json.dump(dict(seal_metadata(envelope),status='sealed',boundaries='Hash/author metadata only; question data excluded from Git'),stream,ensure_ascii=False,indent=2)


def ensure_unused(envelope):
    if (audit_directory()/('used_'+envelope['dataset_sha256']+'.json')).exists():
        raise ValueError('Sealed dataset already consumed, including copies at another path')


def consume_seal(path,protocol):
    envelope=load_seal(path,protocol);directory=audit_directory();directory.mkdir(parents=True,exist_ok=True)
    with (directory/('used_'+envelope['dataset_sha256']+'.json')).open('x',encoding='utf-8') as stream:
        json.dump(dict(seal_metadata(envelope),status='attempt_started',started_at=datetime.now(timezone.utc).isoformat(),
                       boundaries='Local Git-auditable misuse guard, not malicious-owner tamper resistance'),stream,ensure_ascii=False,indent=2)
    # Local detail and Git-auditable hash event both precede the first transport.
    load_seal(path,protocol,Path(path).with_suffix('.used.json'))


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--input',required=True);parser.add_argument('--output',required=True);parser.add_argument('--author',required=True)
    parser.add_argument('--protocol-receipt', type=Path, required=True)
    parser.add_argument('--authorize-historical-protocol', action='store_true')
    args=parser.parse_args()
    require_dataset_access(args.protocol_receipt, allow_historical_datasets=args.authorize_historical_protocol)
    require_dataset_access(args.input, allow_historical_datasets=args.authorize_historical_protocol)
    protocol=protocol_hash(json.loads(args.protocol_receipt.read_bytes()),
                           allow_historical_datasets=args.authorize_historical_protocol)
    result=seal(args.input,args.output,args.author,protocol,
                allow_historical_datasets=args.authorize_historical_protocol)
    register_seal(args.output,protocol)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
