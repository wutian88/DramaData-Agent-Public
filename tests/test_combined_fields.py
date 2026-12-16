import pytest

from agent.combined import combined_fields


@pytest.mark.parametrize('status', ['ok', 'empty', 'failed'])
@pytest.mark.parametrize('knowledge', ['match', 'fallback', 'other', 'refused'])
def test_combined_branch_contract(status, knowledge):
    wf = dict(status=status, rows=[{'n': 3}], sql='query', snapshot={'version': 'v1'})
    rag = dict(
        behavior='refuse' if knowledge == 'refused' else 'answer',
        definitions={'dau': 'DAU'} if knowledge == 'match' else {},
        metric='other' if knowledge in ('other', 'match') else 'dau',
        definition='fallback', citations=['c1'], index_id='k1',
    )
    out = combined_fields(wf, rag, metric='dau', asof='2026-01-01', plan={})
    data_ok = status != 'failed'
    rag_ok = knowledge in ('match', 'fallback')
    assert out['partial'] == (data_ok != rag_ok)
    assert out['partial_failures'] == ([] if data_ok else ['workflow']) + ([] if rag_ok else ['rag'])
    assert out['behavior'] == ('answer' if data_ok or rag_ok else 'error')
    assert out.get('citations', []) == (['c1'] if rag_ok else [])
    assert out.get('definition', '') == {'match': 'DAU', 'fallback': 'fallback'}.get(knowledge, '')
    assert out.get('sql') == ('query' if data_ok else None)
    if not data_ok:
        assert not out.get('rows')
    if status == 'empty':
        assert '暂无数据' in out['answer']
