"""Explicit backend selection; each model family owns its index and accounting paths."""
import os
from pathlib import Path
from urllib.parse import urlsplit
from .store import IndexStore


def create_store(backend,base,root,*,scope_validator=None):
    base=Path(base).resolve()
    if backend=='fake':
        from .embeddings import FakeEmbedding
        embedder=FakeEmbedding();name='indexes-fake'
    elif backend=='remote':
        from .remote import DashScopeEmbedding
        embedder=DashScopeEmbedding(base/'api');name='indexes'
    elif backend=='gemini':
        from .gemini import GeminiEmbedding
        embedder=GeminiEmbedding(base/'api'/'gemini',scope_validator=scope_validator);name='indexes-gemini'
    else:raise ValueError('unknown knowledge embedding backend')
    corpus=base/'corpus' if (base/'corpus'/'manifest.json').is_file() else None
    qdrant_url = os.getenv('KNOWLEDGE_STAGE2_QDRANT_URL')
    qdrant = None
    if qdrant_url:
        address = urlsplit(qdrant_url)
        api_key = os.getenv('KNOWLEDGE_STAGE2_QDRANT_KEY')
        ca_file = os.getenv('KNOWLEDGE_STAGE2_QDRANT_CA')
        if (
            backend != 'fake' or address.scheme not in ('http', 'https') or address.hostname != '127.0.0.1'
            or not address.port or address.username or address.password or address.path not in ('', '/')
            or address.query or address.fragment or not api_key
        ):
            raise ValueError('stage 2 Qdrant requires fake embeddings and authenticated loopback')
        if address.scheme == 'https':
            if not ca_file or not Path(ca_file).is_file():
                raise ValueError('stage 2 Qdrant HTTPS requires a readable CA file')
            qdrant = (qdrant_url, api_key, str(Path(ca_file).resolve()))
        elif ca_file:
            raise ValueError('stage 2 Qdrant CA requires HTTPS')
        else:
            qdrant = (qdrant_url, api_key)
    return IndexStore(base/name,root,embedder,corpus,qdrant=qdrant)
