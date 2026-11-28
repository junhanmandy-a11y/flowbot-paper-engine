"""Dealer GEX heatmap snapshots: fetching (pluggable), frame-aligned caching and feature scoring.

Snapshot schema used internally:
  {"ticker": "MU", "spot": 931.0, "generated_at": "2026-10-15T15:40:00Z",
   "cells": [{"strike": 900.0, "expiration": "2026-10-19", "gex": 5e7}, ...]}

Sources (FLOWBOT_HEATMAP):
  file   STATE/heatmap/<TICKER>.json in the schema above (or the raw API schema, auto-normalised)
  ibkr   computed from the IBKR option chain (gamma × open interest per contract, see ibkr.gex_snapshot)
  yhs    pluggable GEX API client found in GEX_CLIENT_DIR (module `yhs_client`, Client().get(path))
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, ibkr
from .hm_labels import label

HM_FETCH_VERSION = "f4-2026-11-28"
IBKR_DEFAULTS = {"window_pct": 0.25, "max_strikes": 24, "max_expiries": 6, "horizon_days": 45}
FRAME_SEC, GRACE_SEC, RETRY_SEC, LIVE_SEC = 300, 10, 60, 1200


def gen_ts(generated_at: str | None) -> float | None:
    if not generated_at:
        return None
    try:
        return datetime.fromisoformat(generated_at.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def next_due(generated_at: str | None, now_ts: float) -> float | None:
    """When the next 5-minute GEX frame should be available (None if the snapshot is no longer live)."""
    g = gen_ts(generated_at)
    if g is None or now_ts - g > LIVE_SEC:
        return None
    return g + 2 * FRAME_SEC + GRACE_SEC


def lag_min(generated_at: str | None, now_ts: float) -> float | None:
    g = gen_ts(generated_at)
    return None if g is None else (now_ts - g) / 60


def stale(generated_at: str | None, now_ts: float, max_min: float = 13) -> str | None:
    lag = lag_min(generated_at, now_ts)
    if lag is None:
        return "heatmap 没有生成时间"
    return f"heatmap 延迟 {lag:.0f} 分钟（>{max_min:g}）" if lag > max_min else None


def normalise(ticker: str, raw: dict) -> dict:
    """Accept either the internal schema or the raw API schema (spot_usd / strike_usd / net_dealer_gex_usd)."""
    data = raw.get("data", raw)
    if "cells" in data and data["cells"] and "gex" in data["cells"][0]:
        return {"ticker": data.get("ticker", ticker), "spot": data.get("spot"),
                "generated_at": data.get("generated_at"), "cells": data["cells"]}
    return {"ticker": ticker, "spot": data.get("spot_usd", data.get("spot")), "generated_at": data.get("generated_at"),
            "cells": [{"strike": c.get("strike_usd", c.get("strike")), "expiration": c.get("expiration"),
                       "gex": c.get("net_dealer_gex_usd", c.get("gex"))} for c in data.get("cells") or []]}


def file_snapshot(ticker: str, cache_dir: Path) -> dict:
    p = cache_dir / f"{ticker}.json"
    if not p.exists():
        raise FileNotFoundError(f"no heatmap file for {ticker}: {p}")
    return normalise(ticker, json.loads(p.read_text(encoding="utf-8")))


def yhs_snapshot(ticker: str) -> dict:
    sys.path.insert(0, str(config.GEX_CLIENT_DIR))
    import yhs_client  # type: ignore  # pluggable GEX API client
    return normalise(ticker, yhs_client.Client().get(f"/v1/derived/heatmap/{ticker}/snapshot"))


def fetch_snapshot(ticker: str, cache_dir: Path, cache_sec: int = 600, *, expiry: str | None = None,
                   opts: dict | None = None, source: str | None = None) -> dict:
    """Return a heatmap snapshot for `ticker`, from the configured source, with frame-aligned caching.
    `expiry` (the alert's) lets the IBKR builder extend its horizon; a cached IBKR snapshot that does not
    reach that expiry is rebuilt."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    source = source or config.HEATMAP_SOURCE
    if source == "file":
        return file_snapshot(ticker, cache_dir)
    p = cache_dir / f"{ticker}.json"
    if p.exists():
        now, age = time.time(), time.time() - p.stat().st_mtime
        try:
            cached = json.loads(p.read_text())
        except ValueError:
            cached = None
        if cached is not None:
            due = next_due(cached.get("generated_at"), now)
            fresh = (now < due or age < RETRY_SEC) if due is not None else age < cache_sec
            if expiry and cached.get("horizon") and cached["horizon"] < expiry:
                fresh = False
            if fresh:
                return cached
    if source == "ibkr":
        o = {**IBKR_DEFAULTS, **(opts or {})}
        snap = ibkr.gex_snapshot(ticker, expiry=expiry, window_pct=o["window_pct"], max_strikes=o["max_strikes"],
                                 max_expiries=o["max_expiries"], horizon_days=o["horizon_days"])
    else:
        snap = yhs_snapshot(ticker)
    p.write_text(json.dumps(snap))
    day, hms = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H%M%S").split()
    arch = config.STATE_DIR / "hm_snapshots" / day
    arch.mkdir(parents=True, exist_ok=True)
    (arch / f"{ticker}_{hms}.json").write_text(json.dumps(snap))
    return snap


def per_strike(cells: list[dict], max_expiry: str | None) -> dict[float, float]:
    """Aggregate net dealer GEX per strike over expirations <= max_expiry (all expirations if None)."""
    agg: dict[float, float] = {}
    for c in cells:
        if c.get("strike") is None or c.get("gex") is None:
            continue
        if max_expiry and c.get("expiration") and c["expiration"] > max_expiry:
            continue
        agg[float(c["strike"])] = agg.get(float(c["strike"]), 0.0) + float(c["gex"])
    return agg


def features(snap: dict, *, right: str, strike: float, expiry: str, spot: float | None = None,
             window_pct: float = 0.25, thick_ratio: float = 0.40, spring_pct: float = 0.025, **_) -> dict:
    """Structural features + directional alignment score (-1..2) for one contract."""
    spot = spot or snap.get("spot")
    if not spot:
        return {"ok": False, "reason": "无现价"}
    cells = snap.get("cells") or []
    agg = per_strike(cells, expiry) or per_strike(cells, None)
    lab = label(agg, spot, right, strike, win=window_pct, target="wall", thick=thick_ratio, spring=spring_pct) if agg else None
    if not lab:
        return {"ok": False, "reason": "窗口内无节点"}
    up = right == "C"
    ahead = (lab["side"] == "上") == up
    score = (1 if lab["path"] == "薄" else 0) + (1 if ahead and lab["sign"] == "-" else 0) \
        - (1 if lab["structure"] == ("悬崖" if up else "跳板") else 0)
    la = label(per_strike(cells, None), spot, right, strike, win=window_pct, target="wall", thick=thick_ratio, spring=spring_pct)
    fmt = lambda l: f"GEX {l['structure']}结构 | 主导墙{l['sign']}{l['side']} | 路径{l['path']}"
    return {"ok": True, "spot": spot, "generated_at": snap.get("generated_at"), "structure": lab["structure"],
            "dominant": {"strike": lab["dom_strike"], "sign": lab["sign"], "side": lab["side"], "ahead": ahead},
            "path_ratio": round(lab["path_ratio"], 3), "path": "路径" + lab["path"], "score": score,
            "label": fmt(lab), "label_all": fmt(la) if la else None}
