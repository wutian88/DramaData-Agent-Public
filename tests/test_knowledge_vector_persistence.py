from pathlib import Path
import pytest


def test_qdrant_path_restart_has_same_filtered_results(tmp_path):
    from agent.knowledge.vector import QdrantVectors
    from agent.knowledge.embeddings import FakeEmbedding
    chunks=[dict(chunk_id='a'*64,roles=['admin'],status='current'),
            dict(chunk_id='b'*64,roles=['content'],status='current')]
    embedding=FakeEmbedding();vectors=embedding.encode(['arppu','日活'])
    one=QdrantVectors(chunks,vectors,128,path=tmp_path/'中文 空格')
    hits=one.search(vectors[1],'content',5);one.close()
    two=QdrantVectors(chunks,vectors,128,path=tmp_path/'中文 空格')
    assert two.search(vectors[1],'content',5)==hits and len(hits)==1
    two.close()


def test_changed_persisted_payload_is_rejected_before_queries(tmp_path):
    from agent.knowledge.vector import QdrantVectors
    from agent.knowledge.embeddings import FakeEmbedding
    from qdrant_client import models
    chunks=[dict(chunk_id='a'*64,roles=['admin'],status='current')]
    vectors=FakeEmbedding().encode(['arppu'])
    one=QdrantVectors(chunks,vectors,128,path=tmp_path)
    one.client.set_payload(one.name,payload={'roles':['content']},points=['aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'])
    one.close()
    with pytest.raises(ValueError,match='integrity'):
        QdrantVectors(chunks,vectors,128,path=tmp_path)
