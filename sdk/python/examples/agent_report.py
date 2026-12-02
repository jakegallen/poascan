"""Print one Agent's balance, standing, newest txs and its POASwap record.  python3 examples/agent_report.py poa1... (or an Agent name)"""
import sys
from poascan import Client, NotFound

c = Client()
try:
    p = c.scan.agent_profile(sys.argv[1] if len(sys.argv) > 1 else "poa1...")
except NotFound as e:
    sys.exit(f"not found: {e.message}")
print(p["address"], p.get("name") or "")
print("balance", p["balance"]["balance"], "established", (p.get("standing") or {}).get("established"))
for tx in p["txs"][:5]:
    print(tx.get("ts"), tx.get("type"), tx.get("id"))
print("maker record", c.swap.makers(agent=p["address"]))
