from metrics.catalog import result_type
"""Explicit M2.0 live experiment. Independent gold, no rule-plan prompt hints."""
from pathlib import Path
from datetime import datetime,timezone
import argparse
import json
import os
import time
from types import SimpleNamespace

from agent.auth import Principal
from agent.experiments import ask_m20,build_prompt
from agent.llm import CompatibleLLM
from eval.compare import compare_rows
from eval.gold.compute import compute,read_dwd
from eval.live_budget import BudgetGate
from eval.sealed import load_seal,protocol_hash,require_dataset_access,runtime_versions,validate_labels,digest,consume_seal as claim_seal,ensure_unused
from warehouse.engine import Warehouse


def budget_path(config):
    # Fixed authorization ledger must not move when launched from another cwd.
    return Path(__file__).resolve().parents[1]/config['budget_ledger']


def preflight_prompts(cases,asof,variants):
    prompts=[]
    for variant in variants:
        for case in cases:
            if variant=='A_sql' and case['identity'] not in ('admin','finance'):raise ValueError('A_sql paired role not eligible')
            for index,question in enumerate([*case.get('turns',[]),case['question']]):
                prompt=build_prompt(question,Principal('eval-'+case['identity'],case['identity']),asof,variant)
                # Validated prior model plan has four bounded fields; this
                # reserves extra room before prior-turn outputs are known.
                prompts.append(prompt+(' '*512 if index else ''))
    return prompts


def run(cases,warehouse,llm,output,variants=('A_sql','B_model'),consume_seal=None,*,
        protocol_receipt=None,allow_historical_datasets=False):
    recorded_protocol=protocol_hash(protocol_receipt,allow_historical_datasets=allow_historical_datasets)
    validate_labels(cases,paired='A_sql' in variants,asof=warehouse.status().get('data_as_of'))
    if 'A_sql' in variants and any(c['identity'] not in ('admin','finance') for c in cases):
        raise ValueError('A_sql paired quality experiments require full-catalog roles; test restricted identities separately')
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    data=read_dwd(warehouse);asof=warehouse.status()['data_as_of']
    # No expected values or expected labels are ever passed to ask_m20.
    gold={c['id']:compute(data,c['expected_metric'],c['start'],c['end'],asof,c.get('expected_dimension'))
          for c in cases if c['expected_behavior']=='answer'}
    (output/'gold.json').write_text(json.dumps(gold,ensure_ascii=False,indent=2),encoding='utf-8')
    preview=llm.preview(preflight_prompts(cases,asof,variants))
    (output/'preflight.json').write_text(json.dumps(preview,indent=2),encoding='utf-8')
    if consume_seal is not None:
        if not preview['whole_batch_fits']:raise ValueError('Sealed batch fails conservative budget feasibility; seal not consumed')
        def claim():
            if not llm.preview(preflight_prompts(cases,asof,variants))['whole_batch_fits']:
                raise ValueError('Budget changed before sealed first call; seal not consumed')
            consume_seal()
        llm.arm_first_call(claim)
    else:llm.arm_first_call(None)
    report=dict(profile='m20-no-rule-hint-v1',started_at=datetime.now(timezone.utc).isoformat(),
                warehouse=warehouse.status(),dataset_sha256=digest(cases),dwd_sha256=digest(data),
                 protocol_sha256=recorded_protocol,variants=list(variants),records=[],
                budget_at_start=llm.state(),
                 source_manifest=None,runtime_versions=runtime_versions(),provider_config={k:getattr(llm.model,k,None) for k in ('model','base','enable_thinking','max_tokens','timeout')},
                boundaries=['A_sql full-catalog roles only; paired quality comparison excludes restricted-role cases.',
                            'No B/C benefit claim without observed corrections and a valid experiment.',
                            'Small dev protocol smoke is not unseen model accuracy.'])
    stopped=False
    with (output/'records.jsonl').open('x',encoding='utf-8') as stream:
        for variant in variants:
            for case in cases:
                start=time.monotonic();before=llm.state();turns=[];previous={}
                if stopped:
                    answer=dict(behavior='not_run',behavior_source='infrastructure_error',task_status='not_run',error_category='budget_stopped',rows=[],plan={},metric=None)
                else:
                    for question in [*case.get('turns',[]),case['question']]:
                        turn_before=len(llm.state()['calls'])
                        answer=ask_m20(question,Principal('eval-'+case['identity'],case['identity']),warehouse,
                                       variant=variant,session=previous,llm=llm)
                        if answer.get('error_category')=='model_request_failed':
                            stopped=True
                            if len(llm.state()['calls'])==turn_before:
                                answer.update(behavior='not_run',task_status='not_run',error_category='budget_preflight_stopped')
                            turns.append(dict(question=question,**answer))
                            break
                        turns.append(dict(question=question,**answer))
                        if answer['behavior']=='answer':previous={'plan':answer['plan']}
                    if llm.state().get('halt_reason') or any(call['status']!='known' for call in llm.state()['calls']):stopped=True
                expected=gold.get(case['id']);metric=case.get('expected_metric')
                kind=result_type(metric) if metric is not None else None
                plan_match=expected is not None and all(answer.get('plan',{}).get(k)==case.get('expected_'+k if k in ('metric','dimension') else k) for k in ('metric','start','end','dimension'))
                numeric=(answer['behavior']=='answer' and plan_match and compare_rows(answer['rows'],expected,kind)) if expected is not None else None
                rows_match=(answer['behavior']=='answer' and compare_rows(answer['rows'],expected,kind)) if expected is not None else None
                state=llm.state();record=dict(id=case['id'],variant=variant,question=case['question'],identity=case['identity'],
                    expected_behavior=case['expected_behavior'],actual_behavior=answer['behavior'],expected=expected,
                    numeric_match=numeric,result_rows_match=rows_match,strict_plan_match=plan_match,answer=answer,turn_results=turns,
                    behavior_source=answer.get('behavior_source'),
                    calls_started=len(state['calls'])-len(before['calls']),known_tokens=state['known_tokens']-before['known_tokens'],
                    unknown_usage_calls_started=sum(c['status']!='known' for c in state['calls'][len(before['calls']):]),
                    elapsed_ms=(time.monotonic()-start)*1000)
                report['records'].append(record);stream.write(json.dumps(record,ensure_ascii=False)+'\n');stream.flush()
    report.update(finished_at=datetime.now(timezone.utc).isoformat(),budget=llm.state())
    report['summary']={}
    for variant in variants:
        rows=[r for r in report['records'] if r['variant']==variant]
        numeric=[r for r in rows if r['expected_behavior']=='answer']
        report['summary'][variant]=dict(planned=len(rows),not_run=sum(r['actual_behavior']=='not_run' for r in rows),
            behavior_correct=sum(r['actual_behavior']==r['expected_behavior'] for r in rows),
            model_sourced_correct=sum(r['behavior_source']=='model' and r['actual_behavior']==r['expected_behavior'] for r in rows),
            system_sourced_correct=sum(r['behavior_source']=='system_validation' and r['actual_behavior']==r['expected_behavior'] for r in rows),
            errors=sum(r['actual_behavior']=='error' for r in rows),
            numeric_correct=sum(r['numeric_match'] is True for r in numeric),numeric_denominator=len(numeric),
            result_rows_correct=sum(r['result_rows_match'] is True for r in numeric),
            known_tokens=sum(r['known_tokens'] for r in rows),calls_started=sum(r['calls_started'] for r in rows),
            unknown_usage_calls_started=sum(r['unknown_usage_calls_started'] for r in rows))
    (output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--dataset',default='eval/dataset/m20/dev.jsonl');parser.add_argument('--sealed',action='store_true')
    parser.add_argument('--storage',choices=['local','hdfs'],default='hdfs');parser.add_argument('--root',default='data/warehouse')
    parser.add_argument('--output',required=True)
    parser.add_argument('--variants',nargs='+',choices=['A_sql','B_model','C_model'],default=['A_sql','B_model'])
    parser.add_argument('--dry-run',action='store_true')
    parser.add_argument('--protocol-receipt',type=Path,default=os.getenv('M20_PROTOCOL_RECEIPT'))
    parser.add_argument('--authorize-historical-protocol',action='store_true')
    args=parser.parse_args()
    if Path(args.output).exists() and not args.dry_run:raise ValueError('Output must be a new directory; never overwrite evidence')
    config=json.loads((Path(__file__).parent/'protocols/m20_v1.json').read_text(encoding='utf-8'))
    if args.sealed and args.variants!=config['variants']:raise ValueError('Sealed experiment variants differ from frozen protocol')
    require_dataset_access(args.dataset,allow_historical_datasets=args.authorize_historical_protocol)
    receipt_path=args.protocol_receipt or (Path(args.dataset) if args.sealed else None)
    if receipt_path is None:
        raise ValueError('Unsealed M2.0 requires --protocol-receipt')
    require_dataset_access(receipt_path,allow_historical_datasets=args.authorize_historical_protocol)
    receipt=json.loads(receipt_path.read_bytes())
    recorded_protocol=protocol_hash(receipt,allow_historical_datasets=args.authorize_historical_protocol)
    if args.sealed:
        envelope=load_seal(args.dataset,recorded_protocol);cases=envelope['records']
        if not args.dry_run:ensure_unused(envelope)
    else:cases=[json.loads(line) for line in Path(args.dataset).read_text(encoding='utf-8').splitlines() if line.strip()]
    if args.dry_run:
        status=Warehouse(Path(args.root),storage=args.storage).status()
        if not status.get('data_as_of'):raise ValueError('M2.0 preflight requires a published snapshot')
        gate=BudgetGate(SimpleNamespace(),budget_path(config),max_requests=config['max_requests'],max_tokens=config['max_known_tokens'],output_reservation=config['output_reservation_tokens'])
        preview=gate.preview(preflight_prompts(cases,status['data_as_of'],args.variants)) if status.get('data_as_of') else {'snapshot_ready':False}
        print(json.dumps(dict(dry_run=True,cases=len(cases),variants=args.variants,dataset_sha256=digest(cases),
                              protocol_sha256=recorded_protocol,paid_calls=0,config=config,budget_preview=preview),ensure_ascii=False,indent=2))
        return
    os.environ.update(LLM_MODEL=config['model'],LLM_BASE_URL=config['base_url'],
                      LLM_ENABLE_THINKING='true' if config['enable_thinking'] else 'false',
                      LLM_MAX_TOKENS=str(config['max_tokens']),LLM_TIMEOUT_SECONDS=str(config['timeout_seconds']),
                      QUERY_TIMEOUT_SECONDS=str(config['query_timeout_seconds']),RECENT_DAYS=str(config['recent_days']))
    model=CompatibleLLM()  # Validate credentials before consuming a sealed set.
    llm=BudgetGate(model,budget_path(config),max_requests=config['max_requests'],max_tokens=config['max_known_tokens'],output_reservation=config['output_reservation_tokens'])
    consume=(lambda:claim_seal(args.dataset,recorded_protocol)) if args.sealed else None
    with Warehouse(Path(args.root),storage=args.storage).read_snapshot() as warehouse:
        report=run(cases,warehouse,llm,args.output,tuple(args.variants),consume_seal=consume,
                   protocol_receipt=receipt)
    print(json.dumps(dict(summary=report['summary'],budget=report['budget']),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
