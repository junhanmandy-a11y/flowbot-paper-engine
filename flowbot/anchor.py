"""ANCHOR: three orthogonal attribution columns recorded on every decision (never alters entry rules).
  trend_state  Bullish / Bearish / Balance            (daily SMA20 deviation + 5-day momentum)
  exec_state   CONFIRMED / WAIT / INVALIDATED
  permission   可执行 / 等待回踩 / 剩余空间不足       (room to the nearest opposing positive GEX wall)
"""
from __future__ import annotations

from datetime import datetime

from . import heatmap

ANCHOR_VERSION = "v2-2026-11-27"
GO, WAIT_PB, NO_ROOM = "可执行", "等待回踩", "剩余空间不足"

GATES = (("单价<", "单价太低"), ("权利金<", "权利金太小"), ("DTE", "到期天数不符"), ("告警已过", "告警已过期"),
         ("时段外", "时段外"), ("黑名单", "黑名单"), ("同合约", "同合约已做过"), ("价差", "价差太宽"), ("已追高", "已追高"),
         ("无报价", "无报价"), ("持仓已满", "持仓已满"), ("今日开仓数", "今日开仓数已满"), ("同标的", "同标的同方向已有仓"),
         ("超单笔预算", "单张超预算"), ("现金不足", "现金不足"), ("只学习", "入场截止后"), ("score", "heatmap 分数低"),
         ("heatmap 延迟", "heatmap 过期"))


def gate_name(reason: str) -> str:
    return next((name for pre, name in GATES if pre in reason), reason)


def _dir(right: str | None) -> str | None:
    return {"C": "Bullish", "P": "Bearish"}.get(right or "")


def _pack(trend, exec_state, permission, trade_dir, wait_reason=None) -> dict:
    return {"anchor_version": ANCHOR_VERSION, "trend_state": trend, "exec_state": exec_state, "permission": permission,
            "trade_dir": trade_dir, "aligned": bool(trend and trade_dir and trend == trade_dir),
            "wait_reason": wait_reason if exec_state == "WAIT" else None}


def daily_trend(style: dict | None) -> str | None:
    if not style or not style.get("ok"):
        return None
    r5, dev = style["ret5d"], style["sma20_dev"]
    if r5 > 0 and dev > 0:
        return "Bullish"
    if r5 < 0 and dev < 0:
        return "Bearish"
    return "Balance"


def remaining(snap: dict | None, right: str, dte: int, now_et: datetime, ex: dict, a: dict,
              expiry: str | None = None, spot: float | None = None) -> dict:
    """Spatial room to the nearest positive GEX wall ahead, and remaining holding time.
    `spot` (independent quote) takes precedence over the heatmap snapshot's own spot."""
    close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    minutes_left = max(0, int((close - now_et).total_seconds() // 60))
    hold_days = max(0, min(ex["max_hold_days"], dte - ex["exit_dte"]))
    out = {"minutes_left": minutes_left, "hold_days_left": hold_days, "target": None, "room_pct": None, "ok": True, "why": None}
    spot = spot or (snap or {}).get("spot")
    if spot and snap:
        cells = snap.get("cells") or []
        agg = heatmap.per_strike(cells, expiry) or heatmap.per_strike(cells, None)
        win = {k: v for k, v in agg.items() if abs(k / spot - 1) <= a["window_pct"]}
        top = max((abs(v) for v in win.values()), default=0.0)
        up = right == "C"
        walls = [k for k, v in win.items() if v > 0 and v >= a["room_wall_ratio"] * top and (k > spot if up else k < spot)]
        if walls:
            tgt = min(walls) if up else max(walls)
            out["target"], out["room_pct"] = tgt, round(abs(tgt / spot - 1), 4)
    if out["room_pct"] is not None and out["room_pct"] < a["min_room_pct"]:
        out["ok"], out["why"] = False, f"前方正墙 {out['target']:g} 只剩 {out['room_pct']:.2%}"
    elif hold_days <= 1 and minutes_left < a["late_minutes"]:
        out["ok"], out["why"] = False, f"只剩 {hold_days} 个持有日且离收盘 {minutes_left} 分钟"
    return out


def flow_state(row: dict, right: str) -> dict:
    """Map an evaluated decision row to (trend_state, exec_state, permission)."""
    trade_dir = _dir(right)
    if row["stage"] == "filter":
        return _pack(None, "INVALIDATED", None, trade_dir)
    trend = daily_trend(row.get("style"))
    room_ok = (row.get("remaining") or {}).get("ok", True)
    if row["stage"] == "filled":
        return _pack(trend, "CONFIRMED", GO if room_ok else NO_ROOM, trade_dir)
    why = gate_name(row.get("reason") or "")
    if row["stage"] == "portfolio":
        return _pack(trend, "WAIT", GO if room_ok else NO_ROOM, trade_dir, f"仓位：{why}")
    return _pack(trend, "WAIT", WAIT_PB if room_ok else NO_ROOM, trade_dir, why)
