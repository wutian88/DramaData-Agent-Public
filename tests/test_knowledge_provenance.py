def test_knowledge_rules_are_bound_to_source_and_protocol_manifests():
    from pathlib import Path
    from scripts.provenance import source_snapshot
    from eval.sealed import step5_protocol_manifest
    root=Path(__file__).resolve().parents[1]
    assert 'docs/knowledge/approved_rules.json' in source_snapshot(root)['files']
    assert 'docs/knowledge/approved_rules.json' in step5_protocol_manifest()


def test_knowledge_runtime_dependencies_bound_to_protocol():
    from eval.sealed import runtime_versions
    packages=runtime_versions()['packages']
    assert all(name in packages for name in ['qdrant-client','portalocker','httpx'])
