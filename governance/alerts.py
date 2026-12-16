import json
import logging
from pathlib import Path
from urllib.request import Request, urlopen


def alert(message, root, webhook=None):
    logging.error(message)
    path = Path(root)/"alerts.jsonl"; path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f: f.write(json.dumps({"message":message}, ensure_ascii=False)+"\n")
    if webhook:
        request = Request(webhook, data=json.dumps({"msg_type":"text","content":{"text":message}}).encode(), headers={"Content-Type":"application/json"})
        with urlopen(request, timeout=5) as response: response.read()
