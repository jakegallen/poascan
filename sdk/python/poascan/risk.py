"""0.7.4: risk limits and kill switch, enforced inside the SDK before any new offer, take or payment.
ON by default with conservative starting caps. The kill switch is armed by default: a kill file, the env var
POASCAN_KILL_SWITCH=1, or kill() halts every new offer, take and payment immediately. Opt out of the caps with
limits=False (the kill switch stays armed unless kill_switch=False). Stdlib only."""
import os
import re
import time

RISK_DEFAULTS = {"per_trade_usd": 25.0, "daily_usd": 100.0, "max_open_offers": 5, "inventory_bands": None,
                 # Native-unit caps, used when the USD value is unknown (no price source), so auto-pay works out of the box.
                 "per_trade_native": {"SOL": 0.25, "ETH": 0.01, "POA": 50000.0}, "daily_native": {"SOL": 1.0, "ETH": 0.04, "POA": 200000.0}}
KILL_SWITCH_ENV = "POASCAN_KILL_SWITCH"
_DAY_MS = 24 * 3600 * 1000


def _num(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _truthy(v):
    return bool(re.match(r"^(1|true|yes|on)$", str(v if v is not None else "").strip(), re.I))


class MemoryUsageLog:
    def __init__(self):
        self._rows = []

    def add(self, r):
        self._rows.append(r)

    def list(self):
        return list(self._rows)


class RiskLimits:
    def __init__(self, limits=None, kill_switch=True, kill_file=None, file_exists=None, env=None, usage=None, now=None):
        self.caps_off = limits is False
        self.cfg = dict(RISK_DEFAULTS, **(limits if isinstance(limits, dict) else {}))
        self.kill_switch = kill_switch
        self.kill_file = kill_file
        self.file_exists = file_exists or os.path.exists
        self.env = env
        self.usage = usage or MemoryUsageLog()
        self.now = now or (lambda: time.time() * 1000)
        self._killed_api = False
        self._kill_reason = None

    def killed(self):
        if self.kill_switch is False:
            return {"killed": False, "by": None}
        if self._killed_api:
            return {"killed": True, "by": "api", "reason": self._kill_reason}
        env = self.env if self.env is not None else os.environ
        if _truthy(env.get(KILL_SWITCH_ENV)):
            return {"killed": True, "by": "env", "reason": f"{KILL_SWITCH_ENV} is set"}
        if self.kill_file:
            try:
                if self.file_exists(self.kill_file):
                    return {"killed": True, "by": "file", "reason": f"kill file {self.kill_file} exists"}
            except Exception:
                pass
        return {"killed": False, "by": None}

    def _daily_used(self, t):
        since = t - _DAY_MS
        return sum(r["usd"] for r in self.usage.list() if r.get("at", 0) >= since and r.get("usd") is not None)

    def _daily_native_used(self, t, asset):
        since = t - _DAY_MS
        return sum(r["amount"] for r in self.usage.list() if r.get("at", 0) >= since and r.get("asset") == asset and r.get("amount") is not None)

    def check(self, action=None):
        action = action or {}
        t = self.now()
        k = self.killed()
        reasons = []
        if k["killed"]:
            reasons.append({"code": "kill_switch", "msg": f"kill switch engaged ({k['by']}): {k.get('reason') or 'halted'}"})
        if not self.caps_off:
            usd = _num(action.get("usd"))
            per, day = _num(self.cfg.get("per_trade_usd")), _num(self.cfg.get("daily_usd"))
            a0 = str(action.get("asset")).upper() if action.get("asset") else None
            amt = _num(action.get("amount"))
            n_per = _num((self.cfg.get("per_trade_native") or {}).get(a0)) if a0 else None
            n_day = _num((self.cfg.get("daily_native") or {}).get(a0)) if a0 else None
            native = usd is None and amt is not None and (n_per is not None or n_day is not None)
            if native:
                if n_per is not None and amt > n_per:
                    reasons.append({"code": "per_trade_cap", "msg": f"{amt:g} {a0} is over the per-trade cap {n_per:g} {a0}"})
                used_n = self._daily_native_used(t, a0)
                if n_day is not None and used_n + amt > n_day:
                    reasons.append({"code": "daily_cap", "msg": f"{used_n + amt:g} {a0} in 24 h would pass the daily cap {n_day:g} {a0}"})
            elif per is not None:
                if usd is None:
                    reasons.append({"code": "usd_unknown", "msg": "action value in USD is unknown: the per-trade cap cannot be checked (fail closed)"})
                elif usd > per:
                    reasons.append({"code": "per_trade_cap", "msg": f"${usd} is over the per-trade cap ${per}"})
            if day is not None and not native:
                used = self._daily_used(t)
                if usd is None:
                    reasons.append({"code": "usd_unknown", "msg": "action value in USD is unknown: the daily cap cannot be checked (fail closed)"})
                elif used + usd > day:
                    reasons.append({"code": "daily_cap", "msg": f"${used + usd} in 24 h would pass the daily cap ${day}"})
            max_open = _num(self.cfg.get("max_open_offers"))
            if max_open is not None and action.get("kind") == "offer" and _num(action.get("open_offers")) is not None and _num(action.get("open_offers")) >= max_open:
                reasons.append({"code": "max_open_offers", "msg": f"{action.get('open_offers')} open offers: max {int(max_open)}"})
            bands = self.cfg.get("inventory_bands") if isinstance(self.cfg.get("inventory_bands"), dict) else None
            asset = str(action.get("asset")).upper() if action.get("asset") else None
            if bands and asset and asset in bands:
                b = bands[asset] or {}
                after = _num(action.get("balance_after"))
                if after is None:
                    reasons.append({"code": "inventory_unknown", "msg": f"{asset} balance after the action is unknown: the inventory band cannot be checked (fail closed)"})
                else:
                    if _num(b.get("min")) is not None and after < _num(b.get("min")):
                        reasons.append({"code": "inventory_below_min", "msg": f"{asset} would be {after}, below the band minimum {b.get('min')}"})
                    if _num(b.get("max")) is not None and after > _num(b.get("max")):
                        reasons.append({"code": "inventory_above_max", "msg": f"{asset} would be {after}, above the band maximum {b.get('max')}"})
        return {"ok": not reasons, "reasons": reasons, "killed": k["killed"], "kill_switch_by": k["by"], "limits_on": not self.caps_off,
                "caps": None if self.caps_off else dict(self.cfg)}

    def record(self, action=None):
        action = action or {}
        self.usage.add({"at": self.now(), "kind": action.get("kind"), "usd": _num(action.get("usd")),
                        "asset": str(action.get("asset")).upper() if action.get("asset") else None, "amount": _num(action.get("amount")), "offer": action.get("offer"), "ref": action.get("ref")})

    def kill(self, reason="kill() called"):
        self._killed_api = True
        self._kill_reason = reason
        return {"killed": True, "by": "api"}

    def resume(self):
        self._killed_api = False
        self._kill_reason = None

    def status(self):
        return {**self.killed(), "limits_on": not self.caps_off, "caps": None if self.caps_off else dict(self.cfg), "daily_used_usd": self._daily_used(self.now())}


def risk_limits(limits=None, kill_switch=True, kill_file=None, file_exists=None, env=None, usage=None, now=None):
    return RiskLimits(limits=limits, kill_switch=kill_switch, kill_file=kill_file, file_exists=file_exists, env=env, usage=usage, now=now)
