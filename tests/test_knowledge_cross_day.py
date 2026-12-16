"""Cold restart and date-boundary retrieval, synthetic sources only."""
from pathlib import Path
import json
import os
import subprocess
import sys
import pytest
from agent.auth import Principal

ROOT=Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('value',['20261117','2026-W47-2',' 2026-11-17','2026-2-03'])
def test_date_format_is_canonical_for_both_search_lanes(value):
    from agent.knowledge.effectiveness import day_number
    with pytest.raises(ValueError):day_number(value)


def test_cold_restart_next_day_keeps_index_identity(tmp_path):
    script=tmp_path/'cold_clock.py'
    script.write_text('''import sys,datetime
real=datetime.datetime
class Clock(real):
    @classmethod
    def now(cls,tz=None):return real.fromisoformat(sys.argv[3]+'T12:00:00').replace(tzinfo=tz)
datetime.datetime=Clock
from agent.knowledge.store import IndexStore
from agent.knowledge.embeddings import FakeEmbedding
from pathlib import Path
s=IndexStore(sys.argv[1],sys.argv[2],FakeEmbedding())
print(s.build() if sys.argv[4]=='build' else s.open()['index_id'])
''',encoding='utf8')
    env=dict(os.environ,PYTHONPATH=str(ROOT),KNOWLEDGE_ALLOW_PAID='0')
    def call(day,action):
        return subprocess.run([sys.executable,str(script),str(tmp_path/'index'),str(ROOT),day,action],
            env=env,capture_output=True,text=True,timeout=30)
    first=call('2026-11-17','build')
    assert first.returncode==0,first.stderr
    second=call('2026-11-18','open')
    assert second.returncode==0,second.stderr
    assert second.stdout==first.stdout


def test_both_lanes_apply_live_effective_date_before_ranking(tmp_path):
    from agent.knowledge.ingestion import generate_corpus,canonical,sha
    from agent.knowledge.store import IndexStore
    from agent.knowledge.embeddings import FakeEmbedding
    from agent.knowledge.service import KnowledgeService
    corpus=tmp_path/'corpus';generate_corpus(ROOT,corpus,variants=1)
    manifest=json.loads((corpus/'manifest.json').read_bytes())
    for name,start,end in [('expires','2026-11-17','2026-11-17'),('future','2026-11-18',None)]:
        doc=dict(doc_id=name,version=1,status='current',roles=['admin'],metric=None,facts={},
                 text='lifecycleuniquetoken',source_type='supplemental',valid_from=start,valid_to=end)
        raw=canonical(doc);(corpus/(name+'.json')).write_bytes(raw);manifest['files'][name+'.json']=sha(raw)
    (corpus/'manifest.json').write_bytes(canonical(manifest))
    store=IndexStore(tmp_path/'index',ROOT,FakeEmbedding(),corpus);identity=store.build()
    day=['2026-11-17']
    with KnowledgeService(store,clock=lambda:day[0]) as service:
        def check(expected):
            result=service.retrieve('lifecycleuniquetoken',Principal('u','admin'),20)
            assert result['status']=='ok' and not result['degraded']
            assert {c['doc_id'] for c in result['chunks']}=={expected}
            assert set(result['chunks'][0]['scores'])=={'lexical','dense','rrf'}
        check('expires')
        day[0]='2026-11-18'
        check('future')
        assert store.open()['index_id']==identity
