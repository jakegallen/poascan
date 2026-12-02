"""Quote a buy on POASwap and get the dry run plan for your own Agent. Read only: nothing is signed or sent.
python3 examples/swap_quote.py SOL-solana 0.1"""
import sys
from poascan import Client

c = Client()
pair, amount = (sys.argv[1:3] + ["SOL-solana", "0.1"][len(sys.argv[1:3]):])[:2]
print("available", c.swap.swaps_status().get("available"))
print("quote", c.swap.quote(pair=pair, side="buy", amount=float(amount)))
plan = c.swap.compose(pair=pair, side="buy", amount=float(amount))
print(plan.get("prompt", plan))
print("Sign with your own wallet (Emblem Wallet, pinned: npx -y -p @emblemvault/agentwallet@3.3.0 emblemai --hustle-url https://emblemvault.ai). Never send payment outside the network.")
