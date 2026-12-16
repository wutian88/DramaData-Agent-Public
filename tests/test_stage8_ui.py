import sys
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest


@pytest.mark.parametrize('case', ['cited', 'partial', 'refuse', 'busy'])
def test_answer_sources_and_capacity(monkeypatch, case):
    # AppTest replaces __main__; spawned validation workers must inherit pytest instead.
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    monkeypatch.setattr(httpx, 'get', lambda *a, **kw: httpx.Response(200, json={}))
    calls = []

    def submit(*args, **kwargs):
        calls.append(1)
        return httpx.Response(429 if case == 'busy' else 200, json={
            'behavior': 'refuse' if case == 'refuse' else 'answer',
            'answer': '合成结果', 'partial': case == 'partial',
            'partial_failures': ['rag'] if case == 'partial' else [],
            'citations': [] if case == 'partial' else [{
                'path': 'metrics/m1.yaml', 'index_id': 'test-index', 'chunk_id': 'test-chunk',
                'source_locator': {'start_line': 1, 'end_line': 57},
            }],
        })

    monkeypatch.setattr(httpx, 'post', submit)
    app = AppTest.from_file(str(Path(__file__).parents[1] / 'app/main.py'), default_timeout=15).run()
    next(t for t in app.text_input if t.label == '业务问题输入').input('日活').run()
    next(b for b in app.button if b.label == '开始智能分析').click().run()
    assert not app.exception and not app.error and len(calls) == 1
    shown = ' '.join(t.value for t in app.text)
    assert ('metrics/m1.yaml · 第 1–57 行' in shown) == (case == 'cited')
    assert ('test-index' in shown) == (case == 'cited')
    if case == 'partial':
        assert any('口径检索未完成' in t.value for t in app.warning)
    if case == 'busy':
        assert any('不会自动重试' in t.value for t in app.warning)
