"""YAML metric contract with executable validation."""
from pathlib import Path
import json
import yaml
from jsonschema import validate

ROOT=Path(__file__).parent
LEGACY_CONSTRAINTS_VERSION='r12-v1'
LEGACY_IDS=frozenset('dau new_users retention_d1 pay_users pay_rate gross_pay refund_amount net_pay_revenue ad_revenue ad_spend cpa roas_d7'.split())
LEGACY_RESULT_TYPES={n:('ratio' if n in ('pay_rate','retention_d1','roas_d7') else 'count' if n in ('dau','new_users','pay_users') else 'money') for n in LEGACY_IDS}
P1_DEPENDENCIES=json.loads((ROOT/'p1_dependencies.json').read_text(encoding='utf-8'))
P1_CONTRACTS=json.loads((ROOT/'p1_contracts.json').read_text(encoding='utf-8'))

def query_constraints(name):
    if name not in catalog:raise ValueError('Unknown metric')
    if 'query_constraints' in catalog[name]:return dict(catalog[name]['query_constraints'])
    if name not in LEGACY_IDS:raise ValueError('Missing explicit constraints')
    lag=6 if name=='roas_d7' else 1 if name=='retention_d1' else 0
    return dict(max_query_days=93-lag,maturity_lag_days=lag,max_scan_days=93)

def result_type(name):
    if name not in catalog:raise ValueError('Unknown metric')
    if 'result_type' in catalog[name]:return catalog[name]['result_type']
    if name in LEGACY_RESULT_TYPES:return LEGACY_RESULT_TYPES[name]
    raise ValueError('Missing result type')


def load_catalog():
    items=[]
    for path in sorted(ROOT.glob('*.yaml')):
        items.extend(yaml.safe_load(path.read_text(encoding='utf-8')))
    validate(items,json.loads((ROOT/'schema.json').read_text(encoding='utf-8')))
    seen=set()
    for metric in items:
        for label in [metric['name'],*metric['synonyms']]:
            key=label.casefold()
            if key in seen: raise ValueError(f'duplicate metric name or synonym: {label}')
            seen.add(key)
    mapping={m['name']:m for m in items}
    problems=strategy_errors(mapping)
    if problems:raise ValueError('; '.join(problems))
    return mapping

def strategy_errors(mapping):
    import sqlglot
    errors=[]
    def equivalent(a,b):
        return a and b and a['source']==b['source'] and sqlglot.parse_one(a['expr'],read='spark')==sqlglot.parse_one(b['expr'],read='spark')
    if any(n in mapping for n in P1_CONTRACTS):
        for parent,contract in P1_DEPENDENCIES.items():
            if parent not in mapping or any(mapping[parent].get(k)!=v for k,v in contract.items()):errors.append('strategy P1 dependency contract mismatch: '+parent)
    for name,m in mapping.items():
        strategy=m['strategy'];kind=strategy['kind']; checks=[]
        if name in P1_CONTRACTS:
            if any(m.get(k)!=v for k,v in P1_CONTRACTS[name].items()):errors.append('P1 fixed template contract mismatch: '+name)
            refs=[v for k,v in strategy.items() if k.endswith('_metric')]
            if any(ref not in mapping for ref in refs):errors.append('strategy invalid reference: '+name)
            if name=='roi_d7' and 'roas_d7' in mapping:
                parent=mapping['roas_d7']
                if any(m[k]!=parent[k] for k in ('numerator','denominator','components','query_constraints')):errors.append('ROI parent mismatch')
            continue
        if name not in LEGACY_IDS:errors.append('unknown metric compiler: '+name)
        if name in LEGACY_IDS and m.get('result_type',LEGACY_RESULT_TYPES[name])!=LEGACY_RESULT_TYPES[name]:errors.append('legacy result type mismatch: '+name)
        lag=6 if name=='roas_d7' else 1 if name=='retention_d1' else 0
        if m.get('query_constraints',dict(max_query_days=93-lag,maturity_lag_days=lag,max_scan_days=93))!=dict(max_query_days=93-lag,maturity_lag_days=lag,max_scan_days=93):errors.append('legacy constraint mismatch: '+name)
        try:
            if kind in ['ratio','active_payer_ratio']:
                checks=[equivalent(m['numerator'],mapping[strategy['numerator_metric']]['numerator']),equivalent(m['denominator'],mapping[strategy['denominator_metric']]['numerator'])]
                if kind=='active_payer_ratio':checks += [strategy['numerator_metric']=='pay_users',strategy['denominator_metric']=='dau',m['filters']==mapping['pay_users']['filters']]
            elif kind in ['net_difference','cohort_roas']:
                checks=[equivalent(m['numerator'],mapping[strategy['gross_metric']]['numerator']),m['filters']==mapping[strategy['gross_metric']]['filters'],equivalent(m['components'][0],mapping[strategy['refund_metric']]['numerator'])]
                if kind=='cohort_roas':checks += [equivalent(m['denominator'],mapping[strategy['spend_metric']]['numerator']),equivalent(m['components'][1],mapping[strategy['ad_metric']]['numerator']),m['observation_window']==strategy['window_days']]
            elif kind=='same_source_ratio':checks=[m['numerator']['source']==m['denominator']['source']=='dwd_spend']
            elif kind=='retention':checks=[m['numerator']['source']=='dwd_activity',m['denominator']['source']=='dwd_users',m['observation_window']==2,strategy['day']==1,m['numerator']['expr']=='COUNT(DISTINCT user_id)',m['denominator']['expr']=='COUNT(DISTINCT user_id)']
            elif kind=='aggregate':checks=[strategy['date_column']==('install_date' if m['numerator']['source']=='dwd_users' else 'dt')]
            else:checks=[False]
            if not all(checks):errors.append('strategy mismatch: '+name)
        except (KeyError,IndexError,TypeError):errors.append('strategy invalid reference: '+name)
    def walk(name,ancestors):
        if name in ancestors:return True
        if name not in mapping:return False
        refs=[v for k,v in mapping[name]['strategy'].items() if k.endswith('_metric')]
        return any(walk(ref,ancestors|{name}) for ref in refs)
    if any(walk(name,set()) for name in mapping):errors.append('strategy reference cycle')
    return errors

catalog=load_catalog()

def validate_catalog():
    load_catalog()
    from agent.guard import TABLE_COLUMNS
    import sqlglot
    from sqlglot import exp
    errors=strategy_errors(catalog)
    for metric in catalog.values():
        for part in [metric['numerator'],metric['denominator'],*metric.get('components',[]),*[dict(expr=f,source=metric['numerator']['source']) for f in metric['filters']]]:
            if not part: continue
            if part['source'] not in TABLE_COLUMNS:
                errors.append('unknown table: '+part['source']); continue
            try:
                expression=sqlglot.parse_one(part['expr'],read='spark')
                for column in expression.find_all(exp.Column):
                    if column.name not in TABLE_COLUMNS[part['source']] or column.table not in ['',part['source']]:
                        errors.append('unknown field: '+part['source']+'.'+column.sql())
            except sqlglot.errors.ParseError as exc: errors.append('invalid expression: '+str(exc))
        if not metric['test_cases']: errors.append('missing test cases: '+metric['name'])
    return errors

def generate_docs():
    lines=['# M1 指标口径（由 YAML 自动生成）','', '简单聚合由YAML表达式/源表/过滤/日期策略直接编译；复杂指标使用显式验证策略引用，禁止描述与编译引用漂移。','', '金额单位为元。ROAS_D7 的七天包括安装日 day 0 至 day 6；数据截至日包含当天。退款按发生日，部分退款逐笔累计。','']
    for m in catalog.values():
        lines += ['## '+m['name']+' — '+m['display_name'],'',m['definition'],'','编译策略：'+json.dumps(m['strategy'],ensure_ascii=False),'', '跨期规则：'+m['reaggregation_rule'],'','注意：'+m['caveats'],'']
    (ROOT.parent/'docs/metrics.md').write_text('\n'.join(lines),encoding='utf-8')


_CATALOG_VERSION_CACHE = (None, None)


def catalog_version():
    global _CATALOG_VERSION_CACHE
    import hashlib
    payload = json.dumps(catalog, ensure_ascii=False, sort_keys=True)
    cached_payload, cached_digest = _CATALOG_VERSION_CACHE
    if cached_payload == payload and cached_digest is not None:
        return cached_digest
    digest = hashlib.sha256(payload.encode()).hexdigest()
    _CATALOG_VERSION_CACHE = (payload, digest)
    return digest


def metric_table_dependencies(metric_id):
    """Return deduplicated [(table_name, date_column), ...] for a metric and its component metrics."""
    deps = []
    seen = set()

    def _add(table, col):
        if table and (table, col) not in seen:
            seen.add((table, col))
            deps.append((table, col))

    def _walk(name, visiting):
        if name in visiting or name not in catalog:
            return
        visiting = visiting | {name}
        m = catalog[name]
        strategy = m.get('strategy') or {}
        kind = strategy.get('kind')
        if kind == 'aggregate':
            _add(m['numerator']['source'], strategy.get('date_column', 'dt'))
        elif kind == 'retention':
            _add('dwd_users', 'install_date')
            _add('dwd_activity', 'dt')
        elif kind == 'derived_offset':
            parent = strategy.get('parent_metric') or strategy.get('base_metric')
            if parent:
                _walk(parent, visiting)
            else:
                for part in [m.get('numerator'), m.get('denominator'), *m.get('components', [])]:
                    if part and part.get('source'):
                        _add(part['source'], 'install_date' if part['source'] == 'dwd_users' else 'dt')
        else:
            refs = [v for k, v in strategy.items() if k.endswith('_metric') and isinstance(v, str)]
            for ref in refs:
                _walk(ref, visiting)
            for part in [m.get('numerator'), m.get('denominator'), *m.get('components', [])]:
                if part and part.get('source'):
                    _add(part['source'], 'install_date' if part['source'] == 'dwd_users' else 'dt')

    _walk(metric_id, set())
    return deps
