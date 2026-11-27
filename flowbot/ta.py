"""Daily technical context (strictly prior closes only: no look-ahead).

Sources (FLOWBOT_BARS):
  file   STATE/daily_bars/<TICKER>.json  -> [{"date": "2026-10-14", "c": 910.0}, ...]
  ibkr   IBKR Client Portal Gateway /iserver/marketdata/history, cached per day under STATE/daily_bars/<day>/
  yhs    GEX_CLIENT_DIR/yhs_bars.fetch_bars(client, ticker), cached per day under STATE/daily_bars/<day>/
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

from . import config, ibkr


def daily_bars(ticker: str, cache_dir: Path, today: date) -> list[dict]:
    flat = cache_dir / f"{ticker}.json"
    if config.BARS_SOURCE == "file":
        if not flat.exists():
            raise FileNotFoundError(f"no daily bars for {ticker}: {flat}")
        return json.loads(flat.read_text(encoding="utf-8"))
    p = cache_dir / today.isoformat() / f"{ticker}.json"
    if p.exists():
        return json.loads(p.read_text())
    if config.BARS_SOURCE == "ibkr":
        bars = ibkr.daily_bars(ticker)
    else:
        sys.path.insert(0, str(config.GEX_CLIENT_DIR))
        import yhs_bars  # type: ignore
        import yhs_client  # type: ignore
        bars = yhs_bars.fetch_bars(yhs_client.Client(), ticker)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(bars))
    return bars


def style(bars: list[dict], right: str, today: date) -> dict:
    """Contrarian-vs-trend score (0..2) from the 5-day return and SMA20 deviation, prior closes only."""
    closes = [b["c"] for b in bars if str(b["date"])[:10] < today.isoformat() and b.get("c")]
    if len(closes) < 21:
        return {"ok": False, "reason": f"日线不足（{len(closes)} 根）"}
    sgn = 1 if right == "C" else -1
    ret5 = closes[-1] / closes[-6] - 1
    sma20 = closes[-1] / (sum(closes[-20:]) / 20) - 1
    a5, a20 = ret5 * sgn, sma20 * sgn
    score = int(a5 < -0.02) + int(a20 < 0)
    return {"ok": True, "ret5d": round(ret5, 4), "sma20_dev": round(sma20, 4),
            "ret5d_aligned": round(a5, 4), "sma20_aligned": round(a20, 4), "score": score,
            "label": f"逆势风格 {score}/2（顺向5日 {a5:+.1%}，相对SMA20 {a20:+.1%}）"}
