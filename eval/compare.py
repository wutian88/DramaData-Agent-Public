"""Result comparison with semantic alignment and explicit numeric tolerances."""
import math

ALIASES={'value':{'value','result','metric_value','amount','ratio','count','total'},'dimension':{'dimension','channel','install_channel','channel_id','campaign','install_campaign','campaign_id','dt','date'}}

def compare_rows(actual,expected,kind='money',ordered=False):
    if kind not in ('count','money','ratio'):raise ValueError('Unknown comparison result type')
    if len(actual)!=len(expected): return False
    if not expected:return True
    columns=list(expected[0])
    def align(row):
        output={};unused=set(row)
        for target in columns:
            if target in row:output[target]=row[target];unused.discard(target);continue
            matches=[key for key in unused if key in ALIASES.get(target,{target})]
            if len(matches)==1:output[target]=row[matches[0]];unused.remove(matches[0])
        remaining=[c for c in columns if c not in output]
        if len(remaining)==len(unused)==1:
            key=next(iter(unused));output[remaining[0]]=row[key];unused.remove(key)
        return output if not unused and set(output)==set(columns) else None
    aligned=[align(row) for row in actual]
    if any(row is None for row in aligned):return False
    def equal(x,y):
        if set(x)!=set(y):return False
        for column,value in y.items():
            candidate=x[column]
            if value is None or candidate is None:
                if value is not None or candidate is not None:return False
            elif isinstance(value,(int,float)) and not isinstance(value,bool):
                if not isinstance(candidate,(int,float)):return False
                tolerance=.01+1e-12 if kind=='money' else max(abs(value)*1e-6,1e-12) if kind=='ratio' else 0
                if not math.isfinite(value) or not math.isfinite(candidate) or abs(value-candidate)>tolerance:return False
            elif candidate!=value:return False
        return True
    if ordered:return all(equal(a,b) for a,b in zip(aligned,expected))
    # Bipartite matching handles duplicate dimension keys and tolerance overlaps.
    edges=[[j for j,row in enumerate(expected) if equal(candidate,row)] for candidate in aligned]
    assigned={}
    def match(i,seen):
        for j in edges[i]:
            if j in seen:continue
            seen.add(j)
            if j not in assigned or match(assigned[j],seen):assigned[j]=i;return True
        return False
    return all(match(i,set()) for i in range(len(aligned)))
