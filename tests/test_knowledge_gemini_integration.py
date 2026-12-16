"""Application wiring and verify isolation; no real cloud requests or old question reads."""
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace


def test_backend_paths_cannot_mix(tmp_path,monkeypatch):
    from agent.knowledge.backends import create_store
    class Gemini:
        prepared_vectors=True
        def __init__(self,base,**kwargs):self.base=base;self.kwargs=kwargs
    monkeypatch.setitem(sys.modules,'agent.knowledge.gemini',SimpleNamespace(GeminiEmbedding=Gemini))
    root=Path(__file__).resolve().parents[1]
    store=create_store('gemini',tmp_path,root)
    assert store.base==tmp_path/'indexes-gemini'
    assert store.embedder.base==tmp_path/'api'/'gemini'
    fake=create_store('fake',tmp_path,root)
    assert fake.base==tmp_path/'indexes-fake'


def test_configured_default_uses_gemini_pointer(tmp_path,monkeypatch):
    import agent.knowledge.service as service
    import agent.knowledge.store as stores
    class Gemini:
        def __init__(self,base,**kwargs):self.base=base
    monkeypatch.setitem(sys.modules,'agent.knowledge.gemini',SimpleNamespace(GeminiEmbedding=Gemini))
    monkeypatch.setenv('KNOWLEDGE_STORE',str(tmp_path))
    monkeypatch.delenv('KNOWLEDGE_EMBEDDING',raising=False)
    target=tmp_path/'indexes-gemini';target.mkdir();(target/'CURRENT.json').write_text('{"index_id":"fixture"}')
    monkeypatch.setattr(service,'_configured',None)
    monkeypatch.setattr(service,'_configured_key',None)
    monkeypatch.setattr(service,'KnowledgeService',lambda store:SimpleNamespace(store=store))
    configured=service.configured_service()
    assert configured.store.base==target


def test_complete_verify_forces_network_gates_off(monkeypatch, tmp_path):
    import scripts.processes as processes
    import scripts.provenance as provenance
    calls=[]
    monkeypatch.setenv('KNOWLEDGE_ALLOW_PAID','1')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_GEMINI','1')
    monkeypatch.setenv('KNOWLEDGE_ALLOW_SILICONFLOW','1')
    monkeypatch.setattr(processes,'run_bounded',lambda command,**kwargs:calls.append(kwargs['env']) or 0)
    monkeypatch.setattr(provenance,'source_snapshot',lambda root:{'files':{},'git_commit':'test'})
    verify = runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts'/'verify.py'))
    receipt = tmp_path / 'protocol-receipt.json'
    assert verify['main'](['--m20-protocol-receipt', str(receipt)]) == 0
    assert len(calls)==11
    gates = ('KNOWLEDGE_ALLOW_PAID', 'KNOWLEDGE_ALLOW_GEMINI', 'KNOWLEDGE_ALLOW_SILICONFLOW')
    assert all(env[gate] == '0' for env in calls for gate in gates)
