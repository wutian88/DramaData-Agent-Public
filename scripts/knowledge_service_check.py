"""Optional isolated Qdrant named-volume smoke, deterministic fake vectors only."""
import argparse
import json
from agent.knowledge.embeddings import FakeEmbedding
from agent.knowledge.vector import QdrantVectors,COLLECTION


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--require-existing',action='store_true')
    args=parser.parse_args()
    chunks=[dict(chunk_id='a'*64,roles=['admin'],status='current'),
            dict(chunk_id='b'*64,roles=['content'],status='current'),
            dict(chunk_id='c'*64,roles=['content'],status='superseded')]
    vectors=FakeEmbedding().encode(['private arppu','public synthetic dau','obsolete dau'])
    if args.require_existing:
        from qdrant_client import QdrantClient
        client=QdrantClient(url='http://127.0.0.1:6335')
        try:
            assert client.collection_exists(COLLECTION),'volume did not retain collection'
            assert client.count(COLLECTION,exact=True).count==3
        finally:client.close()
    with_client=QdrantVectors(chunks,vectors,128,url='http://127.0.0.1:6335')
    try:
        content=with_client.search(vectors[0],'content',5)
        admin=with_client.search(vectors[1],'admin',5)
        assert [key for key,_ in content]==['b'*64]
        assert [key for key,_ in admin]==['a'*64]
        print(json.dumps(dict(synthetic=True,backend='isolated-qdrant-service',
            existing_required=args.require_existing,prefilter_passed=True,points=3)))
    finally:with_client.close()


if __name__=='__main__':main()
