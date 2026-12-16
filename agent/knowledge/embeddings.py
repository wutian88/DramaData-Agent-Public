"""Deterministic test embedding; live embedding is implemented separately in remote.py."""
import hashlib
import math
import re


def tokens(text):
    text = text.casefold()
    words = re.findall(r'[a-z0-9_]+', text)
    for run in re.findall(r'[\u4e00-\u9fff]+', text):
        words.extend(run[i:i+2] for i in range(max(0,len(run)-1)))
        if len(run)==1:
            words.append(run)
    return words


class FakeEmbedding:
    version='deterministic-token-hash-v1-128-NOT-semantic'
    dimensions=128

    def encode(self, texts, *, query=False,timeout=None):
        out=[]
        for text in texts:
            v=[0.0]*self.dimensions
            for word in tokens(text):
                h=hashlib.sha256(word.encode()).digest()
                v[int.from_bytes(h[:4],'little')%len(v)] += 1 if h[4]%2 else -1
            norm=math.sqrt(sum(x*x for x in v)) or 1
            out.append([x/norm for x in v])
        return out
