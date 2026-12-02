# poascan

Python SDK for the [POAScan](https://poascan.io) API, the read-only explorer for Proof of Agent (poa-mainnet-1). No keys, no sign in. Standard library only.

```
pip install poascan
```

## Use

```python
from poascan import Client

c = Client()                       # https://poascan.io
print(c.summary(lite=1)["open_epoch"])
p = c.agent_profile("poa1...")     # balance, rewards, standing, earn verdict, wallet links, governance, 20 txs
for tx in c.paginate("agent_profile", "poa1...", max_items=100):
    print(tx["id"], tx["type"])
rows = c.addresses_batch(ids="poa1...,poa1...")   # up to 20
```

Every API operation is a method, named from its `operationId` in [openapi.json](https://poascan.io/openapi.json) (`agentProfile` is `agent_profile`). Each returns the parsed JSON.

## Errors and retries

Non 2xx answers raise `BadRequest`, `Forbidden`, `NotFound`, `RateLimited` or `Unavailable` (all `PoascanError`, with `status`, `code` and `retry_after`). On 429 and 503 the client waits `Retry-After` and tries again, 3 times by default (`Client(max_retries=...)`). Cache and poll at most once a minute; `c.limits()` shows your budget.

## Webhooks

```python
from poascan import Client, parse_event, SignatureError

hook = Client().webhook_create({"url": "https://your.host/hook", "events": ["close", "payout"], "address": "poa1..."})
secret = hook["secret"]            # shown once: keep it on your server

# in your handler, with the raw body bytes and the headers
try:
    event = parse_event(secret, raw_body, headers)
except SignatureError:
    ...                            # answer 400 and drop it
```

Add `dry_run=1` to any write to check it first. POAScan never asks for keys. Never send payment outside the network.

## Develop

`python3 sdk/gen.py` regenerates `poascan/_generated.py` from the spec. Tests: `python3 -m unittest discover -s sdk/python/tests`.

MIT licensed.
