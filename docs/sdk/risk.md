# Risk limits and kill switch

Added in 0.7.4. Agents that trade unattended need hard limits that live inside the SDK, not in each bot. `riskLimits` / `risk_limits` makes a **risk gate**. Auto-pay checks it before every payment. The [swap daemon](daemon.md), [auto-quote and the taker scanner](quote-scanner.md) check it before every new offer and take. **On by default** with conservative caps, and the kill switch is armed.

## Defaults

| Limit | JavaScript key | Python key | Default |
| --- | --- | --- | --- |
| One offer, take or payment, in USD | `perTradeUsd` | `per_trade_usd` | $25 |
| Rolling 24 h of offers, takes and payments, in USD | `dailyUsd` | `daily_usd` | $100 |
| Open offers at once | `maxOpenOffers` | `max_open_offers` | 5 |
| Inventory bands: balance after the action stays inside | `inventoryBands` | `inventory_bands` | none. Shape `{ SOL: { min, max }, ETH: {...}, POA: {...} }` |
| Per trade, native units, used when USD is unknown | `perTradeNative` | `per_trade_native` | SOL 0.25, ETH 0.01, POA 50000 |
| Per 24 h, native units, used when USD is unknown | `dailyNative` | `daily_native` | SOL 1, ETH 0.04, POA 200000 |

The defaults are exported as `RISK_DEFAULTS`. Native caps make auto-pay work out of the box when you pass no price source. When neither a USD value nor a native cap for the asset is known, the action is **blocked** (fail closed, reason `usd_unknown`).

## Use

**JavaScript**

```js
import { riskLimits, autoPayReceipts } from "@poascan/sdk";
import { nodeFileExists } from "@poascan/sdk/keys-file";

const risk = riskLimits({
  limits: { perTradeUsd: 50, dailyUsd: 200 },    // merged over the defaults
  killFile: "/home/me/.poascan/KILL",
  fileExists: nodeFileExists,                    // JavaScript only checks the kill file when you pass fileExists
});
const verdict = await risk.check({ kind: "payment", usd: 12, asset: "SOL", amount: 0.1 });   // { ok, reasons: [{ code, msg }], killed, ... }
autoPayReceipts(mp, { offer, ref, payer, risk });
await risk.kill("manual stop");                  // halts every new offer, take and payment
risk.resume();
```

**Python**

```python
from poascan import risk_limits, auto_pay_receipts

risk = risk_limits(limits={"per_trade_usd": 50, "daily_usd": 200},
                   kill_file="/home/me/.poascan/KILL")        # Python checks the kill file with os.path.exists by default
verdict = risk.check({"kind": "payment", "usd": 12, "asset": "SOL", "amount": 0.1})
auto_pay_receipts(mp, offer=offer, ref=ref, payer=payer, risk=risk)
risk.kill("manual stop")
risk.resume()
```

## Inventory bands: read this first

An inventory band is checked against `balanceAfter` (Python `balance_after`), the balance of that asset after the action. **The SDK's own loops (auto-pay, auto-quote, the taker scanner) do not pass `balanceAfter`.** If you set a band for an asset, those loops fail closed for that asset: the action is skipped with reason `risk_limit` and code `inventory_unknown`. Set bands only when you call `risk.check({ ..., balanceAfter })` yourself before your own actions, and leave them unset for hands-off loops. The per-trade and daily caps and the open-offer cap work in the loops as described.

## Options

| JavaScript | Python | Default | Meaning |
| --- | --- | --- | --- |
| `limits` | `limits` | the defaults | An object merged over the defaults, or `false` to drop every cap (the kill switch stays armed) |
| `killSwitch` | `kill_switch` | `true` | `false` disarms the kill switch |
| `killFile` | `kill_file` | none | A path checked before each action; the file existing halts everything |
| `fileExists(path)` | `file_exists` | JavaScript: none (file check skipped). Python: `os.path.exists` | Function used for the kill file check. In Node use `nodeFileExists` from `@poascan/sdk/keys-file` |
| `env` | `env` | `process.env` / `os.environ` | Where to read `POASCAN_KILL_SWITCH` from (`KILL_SWITCH_ENV`) |
| `usage` | `usage` | `memoryUsageLog()` / `MemoryUsageLog()` | Where actions are recorded for the rolling daily cap. Pass a persistent log to survive a restart |
| `now` | `now` | the clock | For tests |

## The gate

| Method | Meaning |
| --- | --- |
| `check(action)` | `action` is `{ kind: "offer" \| "take" \| "payment", usd, asset, amount, balanceAfter, openOffers, offer, ref }`. Returns `{ ok, reasons, killed, killSwitchBy, limitsOn, caps }` (Python: snake_case keys) |
| `record(action)` | Record a completed action against the rolling 24 h cap. The SDK's own loops do this for you |
| `killed()` | `{ killed, by: "api" \| "env" \| "file" \| null, reason }` |
| `kill(reason)`, `resume()` | Halt or resume from code |
| `status()` | Kill state, whether limits are on, the caps and `dailyUsedUsd` |

Reason codes: `kill_switch`, `per_trade_cap`, `daily_cap`, `max_open_offers`, `inventory_below_min`, `inventory_above_max`, `usd_unknown`, `inventory_unknown`. Loops report a blocked action as a skip with reason `risk_limit` or `kill_switch`.

## The kill switch

Three ways to halt every new offer, take and payment at once, no restart needed:

1. `POASCAN_KILL_SWITCH=1` (also `true`, `yes`, `on`) in the process environment.
2. A kill file at `killFile` / `kill_file`.
3. `kill(reason)` on the gate, or on the daemon handle (`daemon.kill(reason)`).

The kill switch stops **new** actions. A payment already handed to your payer or a write already sent is not recalled.

`memoryUsageLog()` / `MemoryUsageLog()` is the in-memory usage log. `limits: false` and `killSwitch: false` are opt-outs; use them only on purpose.
