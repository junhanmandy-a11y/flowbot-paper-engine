"""One evaluation + mark-to-market cycle.
  ingest new alerts -> 5-layer funnel (filter / heatmap / execution / anchor / portfolio) -> open paper positions
  -> mark open positions on the live bid and run the exit engine.
Every decision, accepted or rejected at any gate, is appended to decisions.jsonl with its ANCHOR columns."""
from __future__ import annotations

import inspect
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import anchor, config, f1_shadow, feed, heatmap, market_days, quotes, strategy, ta
from .paper import Ledger

ET = ZoneInfo("America/New_York")


def in_rth(now_et: datetime) -> bool:
    return market_days.in_rth(now_et)


def _log(state_dir: Path, row: dict):
    with (state_dir / "decisions.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def evaluate(alerts: list[dict], cfg: dict, ledger: Ledger, state_dir: Path, now_et: datetime,
             *, quote_fn=quotes.snapshot, heatmap_fn=None, bars_fn=None, spot_fn=quotes.spot,
             now_ts: float | None = None) -> list[dict]:
    f, x, h, pf = cfg["filter"], cfg["execution"], cfg["heatmap"], cfg["portfolio"]
    acfg = cfg.get("anchor") or {}
    heatmap_fn = heatmap_fn or (lambda tk, expiry=None: heatmap.fetch_snapshot(tk, state_dir / "heatmap", h["cache_sec"],
                                                                                 expiry=expiry, opts=h.get("ibkr")))
    hm_two_args = len(inspect.signature(heatmap_fn).parameters) >= 2
    bars_fn = bars_fn or (lambda tk: ta.daily_bars(tk, state_dir / "daily_bars", now_et.date()))
    now_ts = now_ts if now_ts is not None else time.time()
    out, passed, capacity = [], [], []

    # ── 1. hard filter ──
    for a in alerts:
        key = feed.contract_key(a)
        row = {"ts": now_et.isoformat(), "alert_ts": a["ts_et"], "event_id": a["event_id"], "key": key,
               "ticker": a["ticker"], "right": a["right"], "premium": a["premium_usd"], "avg": a["avg_price"], "dte": a["dte"]}
        why = strategy.hard_filter(a, f, now_et=now_et)
        if why is None and (ledger.has_contract(key) or any(k == key for _, k, _ in passed)):
            why = "同合约已做过"
        if why:
            out.append({**row, "action": "REJECT", "stage": "filter", "reason": why})
        else:
            passed.append((a, key, row))

    qmap: dict = {}
    if passed:
        try:
            qmap = quote_fn([quotes.option_code(a["ticker"], a["right"], a["strike"], a["expiry"]) for a, _, _ in passed])
        except Exception as e:
            qmap = {"_error": f"{type(e).__name__}: {e}"}

    spot_cache: dict[str, dict] = {}
    for a, key, row in passed:
        # ── underlying spot: independent quote first, heatmap snapshot's own spot as fallback ──
        tk = a["ticker"]
        if tk not in spot_cache:
            try:
                v = spot_fn(tk) if spot_fn else None
                spot_cache[tk] = {"value": v, "source": config.SPOT_SOURCE} if v else {"value": None, "source": None, "reason": "无现价"}
            except Exception as e:
                spot_cache[tk] = {"value": None, "source": None, "reason": f"现价不可用: {type(e).__name__}"}
        spot_info = dict(spot_cache[tk])
        spot = spot_info["value"]
        # ── 2. dealer GEX heatmap ──
        hm, snap = None, None
        if h["enabled"]:
            try:
                snap = heatmap_fn(tk, a["expiry"]) if hm_two_args else heatmap_fn(tk)
                if not spot and snap.get("spot"):
                    spot, spot_info = snap["spot"], {"value": snap["spot"], "source": "heatmap"}
                hm = heatmap.features(snap, right=a["right"], strike=a["strike"], expiry=a["expiry"], spot=spot,
                                      window_pct=h["window_pct"], thick_ratio=h["thick_ratio"], spring_pct=h["spring_pct"])
            except Exception as e:
                hm = {"ok": False, "reason": f"heatmap 不可用: {type(e).__name__}"}
        row["heatmap"] = hm
        row["spot"] = spot_info
        # ── 4. ANCHOR inputs (recorded regardless of outcome) ──
        row["remaining"] = anchor.remaining(snap, a["right"], a["dte"], now_et, cfg["exit"], acfg, expiry=a["expiry"], spot=spot)
        try:
            row["style"] = ta.style(bars_fn(a["ticker"]), a["right"], now_et.date())
        except Exception as e:
            row["style"] = {"ok": False, "reason": f"日线不可用: {type(e).__name__}"}
        if h["gate"] == "soft" and hm and hm.get("ok"):
            lag = heatmap.stale(hm.get("generated_at"), now_ts, h.get("max_lag_min", 13)) if hm.get("generated_at") else None
            if lag:
                out.append({**row, "action": "REJECT", "stage": "heatmap", "reason": lag})
                continue
            if hm["score"] < h["min_score"]:
                out.append({**row, "action": "REJECT", "stage": "heatmap", "reason": f'score {hm["score"]} < {h["min_score"]}'})
                continue
        # ── 3. execution reality gate ──
        q = qmap.get(quotes.option_code(a["ticker"], a["right"], a["strike"], a["expiry"]))
        row["quote"] = q or qmap.get("_error")
        why, px = strategy.execution_gate(a, q, x)
        if why:
            out.append({**row, "action": "REJECT", "stage": "execution", "reason": why})
            continue
        row["f1"] = f1_shadow.tag(px, a["avg_price"])
        # ── 5. portfolio capacity & sizing ──
        day = now_et.strftime("%Y-%m-%d")
        qty = strategy.size(px, pf["budget_per_trade"])
        if now_et.strftime("%H:%M") >= pf.get("entry_end", "16:00"):
            why = f'{pf["entry_end"]} 后只学习不开仓'
        elif len(ledger.open) >= pf["max_open"]:
            why = "持仓已满"
        elif ledger.opened_on(day) >= pf["max_new_per_day"]:
            why = "今日开仓数已满"
        elif pf["one_per_ticker_side"] and ledger.has(a["ticker"], a["right"]):
            why = "同标的同方向已有仓"
        elif qty < 1:
            why = f"单张 ${px * 100:.0f} 超单笔预算"
        elif px * qty * 100 > ledger.d["cash"]:
            why = "现金不足"
        if why:
            out.append({**row, "action": "REJECT", "stage": "portfolio", "reason": why})
            if why in f1_shadow.CAPACITY:
                capacity.append((a, key, px, {**row, "reason": why}))
            continue
        ledger.buy(a, key, px, qty, now_et, hm if hm and hm.get("ok") else None)
        out.append({**row, "action": "OPEN", "stage": "filled", "price": px, "qty": qty})

    order = {a["event_id"]: i for i, a in enumerate(alerts)}
    out.sort(key=lambda r: order[r["event_id"]])
    for r in out:
        r.update(anchor.flow_state(r, r["right"]))
        _log(state_dir, r)
    try:
        f1_shadow.record(capacity, state_dir, now_et)
    except Exception:
        pass
    return out


def mark(cfg: dict, ledger: Ledger, now_et: datetime, *, quote_fn=quotes.snapshot) -> list[dict]:
    """Mark every open position on the live bid and apply EOD flatten / exit rules."""
    if not ledger.open:
        return []
    codes = {p["key"]: quotes.option_code(p["ticker"], p["right"], p["strike"], p["expiry"]) for p in ledger.open}
    qmap = quote_fn(list(codes.values()))
    e = cfg["exit"]
    flat_by = market_days.flat_by(now_et.date(), e.get("flat_by"))
    closed = []
    for p in list(ledger.open):
        q = qmap.get(codes[p["key"]])
        bid = q.get("bid") if q else None
        if bid:
            p["peak"] = max(p["peak"], bid)
            p["last_mark"] = bid
        if flat_by and bid and now_et.strftime("%H:%M") >= flat_by:
            why = "eod_flat"
        else:
            why = strategy.confirm_exit(p, strategy.exit_signal(p, bid, now_et.date(), e), e.get("stop_confirmations", 2))
        if why:
            closed.append(ledger.sell(p, bid if bid else p["last_mark"], why, now_et))
    return closed


def run_once(cfg: dict, state_dir: Path, *, now: datetime | None = None, force: bool = False,
             read_fn=None, quote_fn=quotes.snapshot, heatmap_fn=None, bars_fn=None, spot_fn=quotes.spot) -> dict:
    state_dir.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    ledger = Ledger(state_dir, cfg["portfolio"]["starting_cash"])
    new = feed.ingest(state_dir, now=now, read=read_fn)
    decisions, closed, err, f1_res = [], [], None, None
    active = in_rth(now_et) or force
    if active:
        try:
            decisions = evaluate(new, cfg, ledger, state_dir, now_et, quote_fn=quote_fn, heatmap_fn=heatmap_fn,
                                 bars_fn=bars_fn, spot_fn=spot_fn, now_ts=now.timestamp())
            closed = mark(cfg, ledger, now_et, quote_fn=quote_fn)
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:200]}"
        try:
            f1_res = f1_shadow.mark(cfg, state_dir, now_et, quote_fn=quote_fn)
        except Exception as e:
            f1_res = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    ledger.save()
    return {"now_et": now_et.isoformat(timespec="seconds"), "rth": in_rth(now_et), "new_alerts": len(new),
            "error": err, "decisions": decisions, "closed": closed, "open": len(ledger.open),
            "cash": round(ledger.d["cash"], 2), "equity": round(ledger.equity(), 2), "f1_shadow": f1_res}
