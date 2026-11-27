"""Pure decision functions: hard alert filter -> execution reality gate -> sizing -> exit rules.
No I/O here, so every rule is unit-testable in isolation."""
from __future__ import annotations

from datetime import date, datetime


def hard_filter(a: dict, f: dict, *, now_et: datetime | None = None) -> str | None:
    """Return None if the alert passes, else the rejection reason (logged verbatim to decisions.jsonl)."""
    if a["ticker"] in f["blacklist"]:
        return "黑名单"
    if a["avg_price"] < f["min_avg_price"]:
        return f'单价<{f["min_avg_price"]}'
    if not f["min_dte"] <= a["dte"] <= f["max_dte"]:
        return f'DTE不在{f["min_dte"]}-{f["max_dte"]}'
    if a["premium_usd"] < f["min_premium_usd"]:
        return f'权利金<{f["min_premium_usd"] / 1e3:.0f}K'
    hhmm = a["ts_et"][11:16]
    if not f["session_start"] <= hhmm <= f["session_end"]:
        return "时段外"
    if now_et is not None:
        age = (now_et - datetime.fromisoformat(a["ts_et"])).total_seconds()
        if age > f["max_alert_age_sec"]:
            return f"告警已过 {age / 60:.0f} 分钟"
    return None


def execution_gate(a: dict, q: dict | None, x: dict) -> tuple[str | None, float | None]:
    """Return (reject_reason, fill_price). Fills are always at the live ask, never the alert avg."""
    if not q or not q.get("ask") or not q.get("bid"):
        return ("无报价", None) if x["require_quote"] else (None, round(a["avg_price"] * 1.05, 2))
    m = (q["bid"] + q["ask"]) / 2
    spread = (q["ask"] - q["bid"]) / m
    if spread > x["max_spread_pct"]:
        return f'价差{spread:.0%}>{x["max_spread_pct"]:.0%}', None
    if q["ask"] > a["avg_price"] * (1 + x["max_chase_pct"]):
        return f'已追高{q["ask"] / a["avg_price"] - 1:+.0%}', None
    return None, q["ask"]


def size(price: float, budget: float) -> int:
    return int(budget // (price * 100)) if price > 0 else 0


CONFIRM_LOSS = {"hard_stop"}


def confirm_exit(pos: dict, why: str | None, need: int = 2) -> str | None:
    """Loss exits need `need` consecutive breaching quotes (anti-spike); any recovery resets the counter."""
    if why in CONFIRM_LOSS:
        pos["stop_hits"] = pos.get("stop_hits", 0) + 1
        return why if pos["stop_hits"] >= need else None
    pos["stop_hits"] = 0
    return why


def trail_stop_price(pos: dict, e: dict) -> float | None:
    """Trailing stop level once activated (None while inactive)."""
    peak_ret = pos["peak"] / pos["entry"] - 1
    if peak_ret < e["trail_activate_pct"]:
        return None
    if e.get("trail_mode", "pp") == "pp":
        return pos["entry"] * (1 + max(peak_ret - e["trail_giveback_pct"], e["trail_floor_pct"]))
    return max(pos["entry"] * (1 + e["trail_floor_pct"]), pos["peak"] * (1 - e["trail_giveback_pct"]))


def exit_signal(pos: dict, bid: float | None, today: date, e: dict) -> str | None:
    """Exit decision on the live bid (the price a seller can actually realise)."""
    if (date.fromisoformat(pos["expiry"]) - today).days <= e["exit_dte"]:
        return "dte_exit"
    if (today - date.fromisoformat(pos["opened_at"][:10])).days >= e["max_hold_days"]:
        return "time_exit"
    if bid is None:
        return None
    if bid / pos["entry"] - 1 <= e["hard_stop_pct"]:
        return "hard_stop"
    stop = trail_stop_price(pos, e)
    if stop is not None and bid <= stop:
        return "trailing_stop"
    return None
