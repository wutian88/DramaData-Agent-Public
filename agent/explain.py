"""Pure-stdlib Spark EXPLAIN FORMATTED scan preflight; no SQL parser dependency.

This supplementary check is invoked only after AST authorization for Agent SQL.
It accepts the documented Spark 3.5 parquet scan detail format and fails closed
when required physical evidence cannot be interpreted.
"""
from datetime import date
import posixpath
import re
from urllib.parse import urlsplit

class ExplainError(ValueError):
    pass

TABLES=frozenset('dwd_users dwd_activity dwd_orders dwd_refunds dwd_ad_revenue dwd_spend dws_user_daily dws_drama_daily dws_campaign_daily dws_cohort_daily ads_daily ads_drama_ranking ads_channel_daily ads_cohort_roas'.split())


def _location(value,expected_snapshot):
    root=urlsplit(expected_snapshot)
    target=urlsplit(value.rstrip('/'))
    if root.scheme!='hdfs' or target.scheme!=root.scheme or target.netloc!=root.netloc or target.query or target.fragment:
        raise ExplainError('Scan location is outside published snapshot')
    # Do not normalize away traversal or accept URI encodings which hide it.
    if '%' in target.path or '..' in target.path.split('/') or posixpath.normpath(target.path)!=target.path:
        raise ExplainError('Invalid scan path')
    prefix=root.path.rstrip('/')+'/'
    if not target.path.startswith(prefix): raise ExplainError('Scan location is outside published snapshot')
    relative=target.path[len(prefix):]
    table=relative.split('/')[0]
    if table not in TABLES: raise ExplainError('Unknown physical scan table')
    return table


def _interval(filters,max_days):
    if re.search(r'\bOR\b|\|\|',filters,re.I): raise ExplainError('Disjunctive partition evidence unsupported')
    comparisons=re.findall(r'\bdt(?:#\d+[L]?)?\s*(>=|<=|=|>|<)\s*[\x27\x22]?(\d{4}-\d{2}-\d{2})(?![\dT:]|\s+\d{2}:)',filters)
    lower=[];upper=[]
    for operator,text in comparisons:
        try: value=date.fromisoformat(text)
        except ValueError: raise ExplainError('Invalid physical partition date') from None
        if operator in ('>=','>','='):lower.append(value)
        if operator in ('<=','<','='):upper.append(value)
    if not lower or not upper: raise ExplainError('Missing physical partition bounds')
    days=(min(upper)-max(lower)).days+1
    if days<1 or days>max_days: raise ExplainError('Physical partition interval exceeded')
    return days


def validate_explain(plan,expected_snapshot,required_partition_tables,max_days=93,
                     max_scan_bytes=1_000_000_000,max_scan_partitions=1000,
                     estimated_scan_bytes=None):
    if not isinstance(plan,str) or len(plan)>1_000_000 or not 1<=max_days<=366 or max_scan_bytes<1 or max_scan_partitions<1:
        raise ExplainError('Invalid preflight input or budget')
    required=set(required_partition_tables)
    if not required.issubset(TABLES-{'dwd_users'}): raise ExplainError('Unknown required scan')
    if estimated_scan_bytes is not None:
        if isinstance(estimated_scan_bytes,bool) or not isinstance(estimated_scan_bytes,int) or estimated_scan_bytes<0 or estimated_scan_bytes>max_scan_bytes:
            raise ExplainError('Scan byte budget exceeded or unknown estimate')
    sections=list(re.finditer(r'^\((\d+)\)\s+(.+)$',plan,re.M))
    scans=[]; partitions=0
    for i,section in enumerate(sections):
        title=section.group(2).strip()
        if not re.search(r'\bScan\b|\bFileScan\b',title): continue
        if not re.match(r'(?:Scan|FileScan) parquet(?:\s|$)',title): raise ExplainError('Unsupported physical scan')
        block=plan[section.end():sections[i+1].start() if i+1<len(sections) else len(plan)]
        match=re.search(r'^Location:\s*(.+)$',block,re.M)
        if not match: raise ExplainError('Missing physical scan location')
        raw_location=match.group(1)
        path_groups=re.findall(r'\[([^\[\]]*)\]',raw_location)
        path_text=next((group for group in reversed(path_groups) if '://' in group or group.startswith('/')),None)
        if path_text is None: raise ExplainError('Missing physical scan path list')
        locations=[value.strip() for value in path_text.split(',')]
        declared=re.search(r'(\d+)\s+paths?',raw_location)
        if declared and int(declared.group(1))!=len(locations): raise ExplainError('Incomplete physical scan location evidence')
        if not locations: raise ExplainError('Missing published HDFS location')
        tables={_location(value,expected_snapshot) for value in locations}
        if len(tables)!=1: raise ExplainError('Ambiguous physical scan table')
        table=next(iter(tables))
        days=0
        if table in required:
            filters=re.search(r'^PartitionFilters:\s*(.+)$',block,re.M)
            if not filters: raise ExplainError('Missing physical partition filters')
            days=_interval(filters.group(1),max_days)
            partitions+=days
        scans.append({'table':table,'partition_upper_bound':days})
    seen={scan['table'] for scan in scans}
    if required-seen: raise ExplainError('Required physical scan evidence missing')
    if partitions>max_scan_partitions: raise ExplainError('Total partition scan budget exceeded')
    # Optimized constant-only queries can have no scan. Unknown scan renderings
    # are denied rather than accepted as an empty scan set.
    if not scans and re.search(r'\b(?:FileScan|BatchScan|Scan\s+(?:parquet|jdbc|orc)|InMemoryTableScan)\b',plan,re.I):
        raise ExplainError('Unrecognized physical scan rendering')
    return {'scan_count':len(scans),'scans':scans,'partition_upper_bound':partitions,
            'estimated_scan_bytes':estimated_scan_bytes,'byte_estimate_available':estimated_scan_bytes is not None}
