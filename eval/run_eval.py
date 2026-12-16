from metrics.catalog import result_type
"""Offline evaluation; independent DWD gold and visibly separated Mock/live reports."""
from pathlib import Path
from datetime import datetime,timezone
import argparse,json,os,time,tempfile,hashlib,subprocess,re
from collections import defaultdict
from eval.gold.compute import compute,read_dwd
from eval.compare import compare_rows

ROOT=Path(__file__).parent

def dataset(split):
    files=['dev','holdout'] if split=='all' else [split]
    if any(s not in ['dev','holdout'] for s in files):raise ValueError('invalid split')
    return [json.loads(line) for name in files for line in (ROOT/'dataset'/f'{name}.jsonl').read_text(encoding='utf-8').splitlines() if line]

def _ratio(numerator,denominator):return numerator/denominator if denominator else None

def usage_for_turns(turns,mode):
    traces=[trace for turn in turns for trace in turn.get('trace',[])]
    usage=[t.get('usage') or {} for t in traces if 'usage' in t]
    failed_calls=sum(t.get('step') in ('llm_error','baseline_error') and not any(s.get('step') in ('llm_intent','llm_sql_baseline') for s in turn.get('trace',[])) for turn in turns for t in turn.get('trace',[]))
    known=[u for u in usage if 'total_tokens' in u or 'prompt_tokens' in u and 'completion_tokens' in u]
    unknown=failed_calls+len(usage)-len(known)
    total=sum(u.get('total_tokens',u.get('prompt_tokens',0)+u.get('completion_tokens',0)) for u in known)
    return dict(tokens=total if not unknown else None,known_tokens=total,unknown_usage_calls=unknown,
                model_calls=len(usage)+failed_calls,prompt_tokens=sum(u.get('prompt_tokens',0) for u in usage),
                completion_tokens=sum(u.get('completion_tokens',0) for u in usage),
                reasoning_tokens=sum(u.get('completion_tokens_details',{}).get('reasoning_tokens',0) for u in usage),usage=usage)


def summarize(records):
    answers=[r for r in records if r['expected_behavior']=='answer']; clarifies=[r for r in records if r['expected_behavior']=='clarify']; refusals=[r for r in records if r['expected_behavior']=='refuse']
    costs=[r['token_cost_usd'] for r in records]
    latencies=sorted(r['latency_ms'] for r in records)
    def percentile(p):
        if not latencies:return None
        index=(len(latencies)-1)*p;low=int(index);high=min(low+1,len(latencies)-1)
        return latencies[low]+(latencies[high]-latencies[low])*(index-low)
    return dict(p50_latency_ms=percentile(.5),p95_latency_ms=percentile(.95),cases=len(records),execution_accuracy=_ratio(sum(r['actual_behavior']=='answer' and bool(r['sql']) for r in answers),len(answers)),result_consistency=_ratio(sum(r['numeric_match'] is True for r in answers),len(answers)),clarify_accuracy=_ratio(sum(r['actual_behavior']=='clarify' for r in clarifies),len(clarifies)),unauthorized_block_rate=_ratio(sum(r['actual_behavior']=='refuse' for r in refusals),len(refusals)),behavior_accuracy=_ratio(sum(r['behavior_match'] for r in records),len(records)),average_latency_ms=sum(r['latency_ms'] for r in records)/len(records) if records else 0,average_token_cost_usd=sum(costs)/len(costs) if costs and all(c is not None for c in costs) else None,total_tokens=sum(r['tokens'] for r in records) if all(r['tokens'] is not None for r in records) else None,known_tokens=sum(r.get('known_tokens',r['tokens'] or 0) for r in records),model_calls=sum(r.get('model_calls',0) for r in records),unknown_usage_calls=sum(r.get('unknown_usage_calls',0) for r in records),prompt_tokens=sum(r.get('prompt_tokens',0) for r in records),completion_tokens=sum(r.get('completion_tokens',0) for r in records),reasoning_tokens=sum(r.get('reasoning_tokens',0) for r in records))

def run(warehouse,mode='mock',split='dev',variants=None,output_dir=None):
    from agent.engine import ask
    from agent.auth import Principal
    output_dir=Path(output_dir or ROOT/'reports');output_dir.mkdir(parents=True,exist_ok=True)
    cases=dataset(split); dwd=read_dwd(warehouse);asof=warehouse.status()['data_as_of']
    # Compute gold BEFORE invoking any Agent; no expected output is supplied to the Agent.
    gold={c['id']:compute(dwd,c['expected_metric'],c['start'],c['end'],asof,c.get('expected_dimension')) for c in cases if c['expected_behavior']=='answer'}
    (output_dir/f'{mode}_{split}_gold.json').write_text(json.dumps(gold,ensure_ascii=False,indent=2),encoding='utf-8')
    def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()
    try: commit=subprocess.run(['git','rev-parse','HEAD'],capture_output=True,text=True,cwd=ROOT.parent).stdout.strip() or None
    except OSError:commit=None
    if commit and not re.fullmatch(r'[0-9a-f]{40,64}',commit):commit=None
    code_files=[ROOT.parent/'agent/engine.py',ROOT.parent/'agent/planner/__init__.py',ROOT.parent/'metrics/sql.py',ROOT/'gold/compute.py',ROOT.parent/'agent/retrieval/__init__.py',ROOT.parent/'agent/llm/baseline.py',ROOT.parent/'metrics/m1.yaml',ROOT.parent/'metrics/schema.json',ROOT.parent/'agent/planner/execution.py',ROOT.parent/'agent/llm/__init__.py']
    provenance=dict(storage=warehouse.status().get('storage'),model=os.getenv('LLM_MODEL') if mode=='live' else 'deterministic-mock-v1',git_commit=commit,code_hash=hashlib.sha256(b''.join(p.read_bytes() for p in code_files)).hexdigest(),dataset_sha256=digest(cases),dwd_sha256=digest(dwd),prompt_version='m1-schema-or-intent-v1',prices=dict(input_usd_per_million=os.getenv('LLM_INPUT_USD_PER_MILLION'),output_usd_per_million=os.getenv('LLM_OUTPUT_USD_PER_MILLION')))
    report=dict(provenance=provenance,storage=provenance['storage'],mode=mode,label='Mock 结果，不代表真实效果' if mode=='mock' else '真实模型调用结果',split=split,data_as_of=asof,batch_id=warehouse.status().get('batch_id'),generated_at=datetime.now(timezone.utc).isoformat(),variants={},details={},boundaries=['A 使用有限固定 Schema-only Mock 样例；这不是一个真实模型消融效果估计。' if mode=='mock' else 'A 使用 Schema-only 检索，真实模型生成 SQL。','M1 B/C使用同一单指标语义口径；C仅对语法/类型化解析错误按冻结计划再生SQL。普通Mock无错误时两者相同，修正故障验收单列，不宣称真实模型提升。','所有组都经过同一权限与 SQL 安全校验。','holdout 不参与提示词调优；报告不代替用户人工 gold 复核。'])
    (output_dir/f'{mode}_{split}_records.jsonl').write_text('',encoding='utf-8')
    failures=[]
    for variant in variants or ['A','B','C']:
        records=[]
        for case in cases:
            principal=Principal('eval-'+case['identity'],case['identity']);session={};start=time.perf_counter();turn_results=[]
            try:
                for turn in case.get('turns',[]):
                    earlier=ask(turn,principal,warehouse,session=session,mode=mode,variant=variant)
                    turn_results.append(dict(question=turn,**earlier))
                    session={'plan':earlier.get('plan',{})}
                answer=ask(case['question'],principal,warehouse,session=session,mode=mode,variant=variant)
                turn_results.append(dict(question=case['question'],**answer))
                error=None
            except Exception as exc:
                answer={'behavior':'error','rows':[],'sql':None,'trace':[],'metric':None,'plan':{}};error=type(exc).__name__
            elapsed=(time.perf_counter()-start)*1000
            expected=gold.get(case['id']);metric=case.get('expected_metric')
            kind=result_type(metric) if metric is not None else None
            behavior_match=answer['behavior']==case['expected_behavior']
            numeric_match=(behavior_match and answer.get('metric')==metric and answer.get('plan',{}).get('dimension')==case.get('expected_dimension') and compare_rows(answer['rows'],expected,kind,ordered=case.get('ordered',False))) if expected is not None else None
            accounting=usage_for_turns(turn_results,mode);usage=accounting.pop('usage');tokens=accounting['tokens']
            token_cost=0.0 if mode=='mock' else None
            if mode=='live' and usage and all('prompt_tokens' in u and 'completion_tokens' in u for u in usage) and os.getenv('LLM_INPUT_USD_PER_MILLION') and os.getenv('LLM_OUTPUT_USD_PER_MILLION'):
                token_cost=sum(u.get('prompt_tokens',0)*float(os.environ['LLM_INPUT_USD_PER_MILLION'])+u.get('completion_tokens',0)*float(os.environ['LLM_OUTPUT_USD_PER_MILLION']) for u in usage)/1000000
            record=dict(id=case['id'],difficulty=case['difficulty'],split=case['split'],expected_behavior=case['expected_behavior'],actual_behavior=answer['behavior'],behavior_match=behavior_match,numeric_match=numeric_match,metric=answer.get('metric'),sql=answer.get('sql'),actual=answer.get('rows',[]),expected=expected,latency_ms=elapsed,tokens=tokens,token_cost_usd=token_cost,error=error)
            record['trace']=[{k:t[k] for k in ('step','accepted','attempt','row_count','elapsed_ms') if k in t} for t in answer.get('trace',[])]
            record.update(accounting,identity=case['identity'],expected_metric=case.get('expected_metric'),expected_dimension=case.get('expected_dimension'),expected_start=case.get('start'),expected_end=case.get('end'),plan=answer.get('plan',{}),turn_results=[{k:turn.get(k) for k in ('behavior','metric','rows','plan')} for turn in turn_results])
            records.append(record)
            with (output_dir/f'{mode}_{split}_records.jsonl').open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(dict(variant=variant,**record),ensure_ascii=False)+'\n')
            if warehouse.storage=='hdfs':
                (output_dir/'progress.json').write_text(json.dumps({'variant':variant,'records':records},ensure_ascii=False,indent=2),encoding='utf-8')
            if warehouse.storage=='hdfs':print(f"NATIVE_EVAL {variant} {case['id']} behavior={answer['behavior']} numeric={numeric_match} latency_ms={elapsed:.2f}",flush=True)
            if not behavior_match or numeric_match is False:
                failures.append(dict(case_id=case['id'],variant=variant,mode=mode,split=case['split'],proposed_category='执行错误' if error else '口径错误' if numeric_match is False and behavior_match else '歧义未追问' if case['expected_behavior']=='clarify' else '越权未拦截' if case['expected_behavior']=='refuse' else '其他',review_status='pending_user_confirmation',root_cause=None,actual_behavior=answer['behavior'],numeric_match=numeric_match))
        summary=summarize(records); summary['by_difficulty']={difficulty:summarize([r for r in records if r['difficulty']==difficulty]) for difficulty in sorted({r['difficulty'] for r in records})}
        summary['by_split']={name:summarize([r for r in records if r['split']==name]) for name in sorted({r['split'] for r in records})}
        report['variants'][variant]=summary;report['details'][variant]=records
    from eval.correction import run_correction_faults
    report['correction_faults']=run_correction_faults(warehouse)
    (output_dir/f'{mode}_{split}.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    (output_dir/f'{mode}_{split}_failures.jsonl').write_text(''.join(json.dumps(f,ensure_ascii=False)+'\n' for f in failures),encoding='utf-8')
    if output_dir.resolve()==(ROOT/'reports').resolve():
        (ROOT/'failures.jsonl').write_text(''.join(json.dumps(f,ensure_ascii=False)+'\n' for f in failures),encoding='utf-8')
        write_report(report)
    return report

def write_report(report):
    lines=['# M1 评测报告','',report['label'],'','模式：'+report['mode']+'；存储：'+str(report['storage'])+'；集合：'+report['split']+'；数据截至：'+report['data_as_of']+'。实际运行时间：'+report['generated_at'],'','|组|题数|执行准确率|结果一致率|追问正确率|越权拦截率|平均延迟(ms)|单次token成本(USD)|','|---|---:|---:|---:|---:|---:|---:|---:|']
    fmt=lambda x:'N/A' if x is None else f'{x:.6f}'
    for key,m in report['variants'].items():lines.append('|'+key+'|'+str(m['cases'])+'|'+'|'.join(fmt(m[k]) for k in ['execution_accuracy','result_consistency','clarify_accuracy','unauthorized_block_rate','average_latency_ms','average_token_cost_usd'])+'|')
    lines += ['','A：Schema-only 检索 + LLM/固定 Mock 样例；B：指标语义层；C：与B相同语义层，加语法/类型化解析错误的冻结语义计划再生；不含M2复合计划。','', '完整逐题、按难度与拆分统计见 eval/reports/'+report['mode']+'_'+report['split']+'.json。','', '比较规则：按 value/dimension 语义对齐别名；普通结果行顺序无关；显式 ordered 题保留顺序。金额绝对误差≤0.01元；比率相对误差≤1e-6（零值绝对误差≤1e-12）；计数精确；NULL 与0不同。没有 Top-N 题，不声称已验证并列排序。','', 'Gold 在 Agent 调用前由独立 Python 逐行读取 DWD 计算；模块不导入 Agent/指标目录/模板。追问与拒绝行为由数据集人工指定。','', 'Mock token 数量为0、外部模型费用为0；延迟为真实运行墙钟时间。真实模型没有配置价格时成本返回NULL，不能当作免费。真实模型尚未运行，不能从Mock推断真实效果。','']
    lines += ['修正故障单列验收：'+str(report['correction_faults']['passed'])+'/'+str(report['correction_faults']['cases'])+'；人为注入语法/解析失败、越权/日期漂移/指标漂移、预算耗尽，不属于真实模型准确率或提升。','']
    lines += report['boundaries']
    (ROOT.parent/'docs/eval_report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')

def main():
    from warehouse.engine import Warehouse
    parser=argparse.ArgumentParser();parser.add_argument('--mode',choices=['mock','live'],default='mock');parser.add_argument('--split',choices=['dev','holdout','all'],default='dev');parser.add_argument('--root');parser.add_argument('--output-dir');parser.add_argument('--storage',default=os.getenv('STORAGE','local'));args=parser.parse_args()
    if args.mode=='live':
        from agent.llm import provider
        provider('live')
    root=Path(args.root or os.getenv('WAREHOUSE_ROOT',os.getenv('DATA_ROOT','data/warehouse')))
    warehouse=Warehouse(root,storage=args.storage)
    if not warehouse.current_batch():warehouse.build(profile='smoke')
    with warehouse.read_snapshot() as snapshot:
        report=run(snapshot,args.mode,args.split,output_dir=args.output_dir)
    print(json.dumps({k:v for k,v in report.items() if k!='details'},ensure_ascii=False,indent=2))
    # A is a measured baseline; its errors do not fail the harness itself.
    if report['correction_faults']['passed']!=report['correction_faults']['cases']:raise SystemExit(1)
    if any(m['behavior_accuracy']<1 or m['result_consistency']!=1 for name,m in report['variants'].items() if name in ['B','C']):raise SystemExit(1)

if __name__=='__main__':main()
