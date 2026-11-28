"""Read-only quote adapters (option bid/ask and underlying spot). There is deliberately no order placement
code anywhere in this package.

Sources (FLOWBOT_QUOTES):
  file   STATE/quotes.json  {"US.MU261019C935000": {"bid": 12.4, "ask": 12.6}, ...}
         keys may be Futu codes (US.<TICKER><YYMMDD><C|P><strike*1000>) or OCC symbols (MU261019C00935000)
  ibkr   Interactive Brokers Client Portal Gateway (see ibkr.py)
  futu   local Futu OpenD snapshot via a worker running in the futu-api venv

Underlying spot (FLOWBOT_SPOT, defaults to FLOWBOT_QUOTES):
  file   STATE/spots.json  {"MU": 645.52} or {"MU": {"last": 645.52, "bid": 645.0, "ask": 645.59}}
  ibkr   stock snapshot: last, else bid/ask midpoint
  futu   US.<TICKER> market snapshot: last, else bid/ask midpoint
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
import tempfile
from pathlib import Path

from . import config, ibkr

_WORKER = r'''
import json, sys
from futu import OpenQuoteContext, RET_OK
codes = json.load(open(sys.argv[1])); out = {"ok": False, "q": {}, "err": []}
ctx = OpenQuoteContext(host=sys.argv[3], port=int(sys.argv[4]))
try:
    for i in range(0, len(codes), 300):
        ret, s = ctx.get_market_snapshot(codes[i:i+300])
        if ret != RET_OK:
            out["err"].append(str(s)[:200]); continue
        for _, r in s.iterrows():
            f = lambda k: (None if r.get(k) != r.get(k) else float(r.get(k)))
            out["q"][r["code"]] = {"bid": f("bid_price"), "ask": f("ask_price"), "last": f("last_price"),
                                   "open": f("open_price"), "prev_close": f("prev_close_price"),
                                   "last_trade_at": str(r.get("update_time"))}
    out["ok"] = True
finally:
    ctx.close()
json.dump(out, open(sys.argv[2], "w"))
'''

OPT = re.compile(r"US\.([A-Z.]+?)(\d{6})([CP])(\d+)$")


def option_code(ticker: str, right: str, strike: float, expiry: str) -> str:
    """Futu-style code: US.MU261019C935000 (strike * 1000, no zero padding)."""
    return f"US.{ticker}{expiry[2:4]}{expiry[5:7]}{expiry[8:10]}{right}{int(round(strike * 1000))}"


def occ(code: str) -> str | None:
    """US.SPXW261021P7715000 -> SPXW261021P07715000 (OCC 8-digit strike)."""
    m = OPT.match(code)
    if not m:
        return None
    tk, ymd, right, k = m.groups()
    return f"{tk}{ymd}{right}{int(k):08d}"


def mid(q: dict | None) -> float | None:
    if not q or not q.get("bid") or not q.get("ask"):
        return None
    return (q["bid"] + q["ask"]) / 2


def spread_pct(q: dict | None) -> float | None:
    m = mid(q)
    return (q["ask"] - q["bid"]) / m if m else None


# ── sources ───────────────────────────────────────────────────────────────────────────────────────

def file_snapshot(codes: list[str], path: Path | None = None) -> dict[str, dict]:
    path = path or config.STATE_DIR / "quotes.json"
    if not path.exists():
        raise RuntimeError(f"quote file not found: {path}")
    book = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for c in codes:
        q = book.get(c) or book.get(occ(c) or "")
        if q:
            out[c] = {"bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last")}
    return out


def futu_snapshot(codes: list[str], timeout: int = 60) -> dict[str, dict]:
    codes = sorted(set(codes))
    if not codes:
        return {}
    if not config.FUTU_PY.exists():
        raise RuntimeError(f"Futu venv python not found: {config.FUTU_PY}")
    try:
        socket.create_connection((config.FUTU_HOST, config.FUTU_PORT), timeout=1).close()
    except OSError:
        raise RuntimeError(f"Futu OpenD is not running on {config.FUTU_HOST}:{config.FUTU_PORT}") from None
    with tempfile.TemporaryDirectory() as tmp:
        rq, out = Path(tmp) / "rq.json", Path(tmp) / "out.json"
        rq.write_text(json.dumps(codes))
        subprocess.run([str(config.FUTU_PY), "-c", _WORKER, str(rq), str(out), config.FUTU_HOST, str(config.FUTU_PORT)],
                       capture_output=True, timeout=timeout)
        if not out.exists():
            raise RuntimeError("Futu quote worker produced no output")
        data = json.loads(out.read_text())
    if not data.get("ok"):
        raise RuntimeError(f"Futu quote error: {data.get('err')}")
    return data["q"]


SOURCES = {"file": file_snapshot, "ibkr": ibkr.snapshot_quotes, "futu": futu_snapshot}


def snapshot(codes: list[str]) -> dict[str, dict]:
    """Dispatch to the configured read-only quote source."""
    return SOURCES.get(config.QUOTE_SOURCE, file_snapshot)(sorted(set(codes)))


# ── underlying spot ───────────────────────────────────────────────────────────────────────────────

def _from_quote(q: dict | None) -> float | None:
    if not q:
        return None
    if q.get("last"):
        return float(q["last"])
    m = mid(q)
    return round(m, 4) if m else None


def file_spot(ticker: str, path: Path | None = None) -> float | None:
    path = path or config.STATE_DIR / "spots.json"
    if not path.exists():
        raise RuntimeError(f"spot file not found: {path}")
    v = json.loads(path.read_text(encoding="utf-8")).get(ticker)
    if isinstance(v, (int, float)):
        return float(v)
    return _from_quote(v if isinstance(v, dict) else None)


def ibkr_spot(ticker: str) -> float | None:
    return ibkr.spot_price(ticker)


def futu_spot(ticker: str) -> float | None:
    return _from_quote(futu_snapshot([f"US.{ticker}"]).get(f"US.{ticker}"))


SPOT_SOURCES = {"file": file_spot, "ibkr": ibkr_spot, "futu": futu_spot}


def spot(ticker: str) -> float | None:
    """Underlying spot from the configured read-only source (None when the source has no price)."""
    return SPOT_SOURCES.get(config.SPOT_SOURCE, file_spot)(ticker)
