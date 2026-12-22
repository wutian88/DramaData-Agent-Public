"""Bounded single-metric interpretation; no M2 composite execution."""
from datetime import date,timedelta
import os,re
from agent.knowledge.intent import knowledge_intent
from metrics.catalog import catalog,query_constraints

class UnsupportedDimension(ValueError):
    pass


from agent.observability import timed_stage

@timed_stage("intent")
def parse_question(question,data_as_of,session=None):
    q=question.casefold(); previous=(session or {}).get('plan',session or {})
    # Longest exact label wins over substrings (e.g. net revenue over revenue).
    matches=[]
    for m in catalog.values():
        for label in [m['name'],m['display_name'],*m['synonyms']]:
            if label.casefold() in q: matches.append((len(label),m['name']))
    matches.sort(reverse=True)
    metric=matches[0][1] if matches else previous.get('metric') if any(t in q for t in ['那','改为','改成','按渠道','按计划','呢','再查']) else None
    distinct={m for length,m in matches}
    composite=len(distinct)>1 and any(x in q for x in ['以及','和','同时','比较各','最差','下钻'])
    composite=composite or '下钻' in q
    # A longer metric label can contain another label: resolve those as one metric.
    if metric=='net_pay_revenue': distinct.discard('gross_pay')
    anchor=date.fromisoformat(data_as_of)
    days=int(os.getenv('RECENT_DAYS','7'))
    start=(anchor-timedelta(days=days-1)).isoformat(); end=data_as_of
    normalized_dates=re.sub(r'(\d{4})年\s*(\d{1,2})月\s*(\d{1,2})日?',
                            lambda m:f'{int(m[1]):04d}-{int(m[2]):02d}-{int(m[3]):02d}',question)
    dates=re.findall(r'\d{4}-\d{2}-\d{2}',normalized_dates)
    defaulted=not dates
    if dates:
        start=date.fromisoformat(dates[0]).isoformat(); end=date.fromisoformat(dates[1] if len(dates)>1 else dates[0]).isoformat()
    elif '昨天' in q: start=end=(anchor-timedelta(days=1)).isoformat(); defaulted=False
    elif '今天' in q or '当日' in q: start=end=data_as_of; defaulted=False
    elif m:=re.search(r'(?:最近|近)(\d+)天',q):
        start=(anchor-timedelta(days=int(m.group(1))-1)).isoformat(); defaulted=False
    elif previous.get('start') and any(t in q for t in ['那','改为','改成','呢','再查','按渠道','按计划']):
        start=previous['start']; end=previous['end']; defaulted=False
    max_window=query_constraints(metric)['max_query_days'] if metric else 93
    if (date.fromisoformat(end)-date.fromisoformat(start)).days+1>max_window:
        raise ValueError('Metric date window exceeds bounded scan horizon')
    # Consume only an allowlisted axis prefix, not the rest of a Chinese sentence.
    axis_map={'渠道':'install_channel','计划':'install_campaign','天':'dt','日':'dt','日期':'dt',
              '每天':'dt','每日':'dt','逐日':'dt','dt':'dt','channel':'install_channel',
              'campaign':'install_campaign','install_channel':'install_channel','install_campaign':'install_campaign'}
    tokens=sorted(axis_map,key=len,reverse=True)
    labels=[label.casefold() for m in catalog.values() for label in (m['name'],m['display_name'],*m['synonyms'])]
    axes=[]
    for match in re.finditer(r'按(?:照)?\s*',q):
        tail=q[match.end():]
        token=next((t for t in tokens if tail.startswith(t)),None)
        if token is None:raise UnsupportedDimension('Unsupported dimension')
        rest=tail[len(token):].lstrip(' \t，,：:。？！?')
        if rest.startswith('的'):rest=rest[1:]
        # The remaining sentence is open language, not another allowlist of verbs.
        # Only reject an explicit combination/second axis or an ASCII identifier suffix.
        is_metric=any(rest.startswith(label) for label in labels)
        if re.match(r'^(?:和|与|及|以及|或|、|/|[+*;=()\-])',rest):
            raise UnsupportedDimension('Multiple or unknown dimensions unsupported')
        second=next((t for t in tokens if rest.startswith(t)),None)
        if second and axis_map[second]!=axis_map[token] and not is_metric:
            raise UnsupportedDimension('Multiple dimensions unsupported')
        if token.isascii() and rest and re.match(r'[a-z_]',rest) and not is_metric:
            raise UnsupportedDimension('Unsupported dimension identifier suffix')
        axes.append(axis_map[token])
    if len(set(axes))>1:raise UnsupportedDimension('Multiple dimensions unsupported')
    dimension=axes[0] if axes else 'install_channel' if '渠道' in q else 'install_campaign' if '计划' in q else 'dt' if any(t in q for t in ['每天','每日','按天','逐日']) else previous.get('dimension') if metric and not matches else None
    return dict(metric=metric,start=start,end=end,dimension=dimension,defaulted=defaulted,composite=composite)
