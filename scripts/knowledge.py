"""Explicit knowledge maintenance; cloud embedding requires a separate opt-in."""
import argparse
import json
import os
from pathlib import Path
import time
from agent.knowledge.ingestion import generate_corpus, canonical, sha
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.store import IndexStore,atomic_json
from agent.knowledge.service import KnowledgeService
from agent.knowledge.evaluation import evaluate,assert_gate

ROOT=Path(__file__).resolve().parents[1]


def main():
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['generate','build','evaluate','verify','rollback'])
    p.add_argument('--store',default=os.getenv('KNOWLEDGE_STORE', 'data/knowledge_store'))
    p.add_argument('--embedding',choices=['fake','remote','gemini'],default='gemini')
    p.add_argument('--variants',type=int,default=20)
    p.add_argument('--index-id')
    p.add_argument('--output',default='data/task_d/knowledge_report.json')
    args=p.parse_args()
    base=Path(args.store).resolve()
    os.environ.update(HF_HOME=str(base/'models/hf'),TORCH_HOME=str(base/'models/torch'),
                      HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
    if args.action=='generate':
        manifest=generate_corpus(ROOT,base/'corpus',args.variants)
        print(json.dumps(dict(documents=len(manifest['files']),manifest_sha256=sha(canonical(manifest)),synthetic=True)))
        return
    if args.action=='verify':
        # A small, disposable engineering fixture. Never uses formal SQL datasets or paid models.
        import tempfile
        base.mkdir(parents=True,exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='knowledge-smoke-',dir=base) as temp:
            s=IndexStore(temp,ROOT,FakeEmbedding());s.build()
            with KnowledgeService(s) as service:
                report=evaluate(service);assert_gate(report)
        target=Path(args.output);target.parent.mkdir(parents=True,exist_ok=True)
        atomic_json(target,report)
        print(json.dumps({k:v for k,v in report.items() if k!='details'},ensure_ascii=False))
        return
    from agent.knowledge.backends import create_store
    s=create_store(args.embedding,base,ROOT)
    if args.action=='build':
        if args.embedding=='gemini' and os.getenv('KNOWLEDGE_GEMINI_BUILD_CHILD')!='1':
            import sys
            from scripts.processes import run_bounded
            env=dict(os.environ,KNOWLEDGE_GEMINI_BUILD_CHILD='1',KNOWLEDGE_ALLOW_PAID='0',KNOWLEDGE_ALLOW_GEMINI='0')
            code=run_bounded([sys.executable,'-m','scripts.knowledge','build','--embedding','gemini','--store',str(base)],
                             cwd=ROOT,env=env,timeout=1800)
            if code:raise SystemExit(code)
            return
        started=time.monotonic();identity=s.build();meta=s.open()
        print(json.dumps(dict(index_id=identity,chunks=meta['chunk_count'],elapsed_seconds=time.monotonic()-started,
                              embedded=meta['embedded_count'],reused=meta['reused_count'])))
    elif args.action=='rollback':
        s.rollback(args.index_id);print(json.dumps(dict(activated=args.index_id,identity_still_checked=True)))
    else:
        with KnowledgeService(s) as service:
            report=evaluate(service)
        target=Path(args.output);target.parent.mkdir(parents=True,exist_ok=True);atomic_json(target,report)
        print(json.dumps({k:v for k,v in report.items() if k!='details'},ensure_ascii=False))
        assert_gate(report)


if __name__=='__main__':main()
