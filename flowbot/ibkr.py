"""Interactive Brokers read-only market data via the Client Portal Gateway REST API (stdlib only).

The gateway runs locally (default https://localhost:5000, self-signed cert); you log in once per day in the
browser it opens. Nothing here places, modifies or cancels orders: only /iserver/secdef/*, /iserver/marketdata/*
and /iserver/auth/status are used.

Resolution path for an alert contract  (MU, C, 650, 2026-12-18):
  /iserver/secdef/search?symbol=MU            -> underlying conid (9939)
  /iserver/secdef/info?conid=9939&sectype=OPT&month=DEC26&strike=650&right=C   -> option conid by maturityDate
  /iserver/marketdata/snapshot?conids=...&fields=31,84,86,88,85,6509            -> bid / ask / last

Option conids are cached in STATE/ibkr_conids.json so a live loop only hits snapshot endpoints.

Dealer GEX heatmap (FLOWBOT_HEATMAP=ibkr) is computed from the chain itself:
  /iserver/secdef/strikes?conid=9939&sectype=OPT&month=DEC26          -> strikes, keep the nearest N inside ±window
  /iserver/secdef/info?conid=9939&sectype=OPT&month=DEC26&strike=650  -> every expiry in that month (both rights)
  /iserver/marketdata/snapshot?fields=7309,7638,...                    -> gamma, open interest per contract
  cell GEX = gamma × OI × 100 × spot² × 1%   (calls +, puts −: dealers assumed long calls / short puts)
Field codes follow the Client Portal API field table; check them once against a live gateway with
`python3 -m flowbot gex MU`.
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import config

FIELDS = {"31": "last", "84": "bid", "86": "ask", "88": "bid_size", "85": "ask_size", "6509": "availability",
          "7308": "delta", "7309": "gamma", "7638": "open_interest", "7089": "opt_volume", "7633": "iv"}
NUMERIC = {"last", "bid", "ask", "bid_size", "ask_size", "delta", "gamma", "open_interest", "opt_volume", "iv"}
QUOTE_FIELDS = ("31", "84", "86", "88", "85", "6509")
CHAIN_FIELDS = ("31", "84", "86", "7308", "7309", "7638", "7089")
MONTH_IDX = {m: i + 1 for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
CODE = re.compile(r"US\.([A-Z.]+?)(\d{6})([CP])(\d+)$")
_NUM = re.compile(r"-?\d+(?:\.\d+)?")
_SUFFIX = {"K": 1e3, "M": 1e6, "B": 1e9}


def month_code(expiry: str) -> str:
    """2026-12-18 -> DEC26 (the `month` parameter of /iserver/secdef/*)."""
    return f"{MONTHS[int(expiry[5:7]) - 1]}{expiry[2:4]}"


def month_range(start: date, end: date) -> list[str]:
    """Every DEC26-style month code from start's month to end's month inclusive."""
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{MONTHS[m - 1]}{str(y)[2:]}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def parse_price(v) -> float | None:
    """Snapshot prices arrive as strings, sometimes prefixed (C = prior close, H = halted): 'C55.00' -> 55.0."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    txt = str(v).replace(",", "").strip()
    m = _NUM.search(txt)
    if not m:
        return None
    mult = _SUFFIX.get(txt[m.end():m.end() + 1].upper(), 1.0)
    return round(float(m.group()) * mult, 6)


def split_code(code: str) -> tuple[str, str, float, str] | None:
    """US.MU261218C650000 -> ('MU', 'C', 650.0, '2026-12-18')."""
    m = CODE.match(code)
    if not m:
        return None
    tk, ymd, right, k = m.groups()
    return tk, right, int(k) / 1000, f"20{ymd[:2]}-{ymd[2:4]}-{ymd[4:6]}"


class Client:
    def __init__(self, base_url: str | None = None, *, timeout: float = 15.0, verify_ssl: bool | None = None,
                 cache_path: Path | None = None):
        self.base = (base_url or config.IBKR_BASE_URL).rstrip("/")
        self.timeout = timeout
        verify = config.IBKR_VERIFY_SSL if verify_ssl is None else verify_ssl
        self.ctx = ssl.create_default_context()
        if not verify:                       # the local gateway ships a self-signed certificate
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE
        self.cache_path = cache_path or config.STATE_DIR / "ibkr_conids.json"
        self._cache: dict | None = None
        self.pause = 0.6                     # wait between snapshot re-requests while a subscription warms up

    # ── transport ──
    def _req(self, method: str, path: str, params: dict | None = None):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method=method, headers={"User-Agent": "flowbot/0.3", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"IBKR {method} {path} -> HTTP {e.code}: {e.read()[:200]!r}") from None
        except (urllib.error.URLError, OSError) as e:
            raise RuntimeError(f"IBKR gateway unreachable at {self.base}: {e}") from None
        return json.loads(body) if body.strip() else None

    def get(self, path: str, **params):
        return self._req("GET", path, params)

    def post(self, path: str):
        return self._req("POST", path)

    # ── session ──
    def status(self) -> dict:
        return self.post("/iserver/auth/status") or {}

    def ensure_auth(self):
        s = self.status()
        if not s.get("authenticated"):
            raise RuntimeError("IBKR gateway is not authenticated: open the gateway URL in a browser and log in")
        return s

    def tickle(self):
        return self.post("/tickle")

    # ── contract resolution (cached) ──
    def _load_cache(self) -> dict:
        if self._cache is None:
            self._cache = json.loads(self.cache_path.read_text()) if self.cache_path.exists() else {"underlying": {}, "option": {}}
        return self._cache

    def _save_cache(self):
        if self._cache is not None:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(self._cache, indent=1, sort_keys=True))

    def underlying_conid(self, ticker: str) -> int:
        c = self._load_cache()
        if ticker in c["underlying"]:
            return c["underlying"][ticker]
        rows = self.get("/iserver/secdef/search", symbol=ticker, name="false", secType="STK") or []
        us = [r for r in rows if r.get("symbol") == ticker and any(s.get("secType") == "OPT" for s in r.get("sections") or [])]
        if not us:
            raise RuntimeError(f"IBKR: no optionable US stock found for {ticker}")
        conid = int(us[0]["conid"])
        c["underlying"][ticker] = conid
        self._save_cache()
        return conid

    def option_conid(self, ticker: str, right: str, strike: float, expiry: str) -> int:
        key = f"{ticker}|{right}|{strike:g}|{expiry}"
        c = self._load_cache()
        if key in c["option"]:
            return c["option"][key]
        rows = self.get("/iserver/secdef/info", conid=self.underlying_conid(ticker), sectype="OPT",
                        month=month_code(expiry), strike=f"{strike:g}", right=right) or []
        want = expiry.replace("-", "")
        hit = [r for r in rows if str(r.get("maturityDate")) == want and abs(float(r.get("strike", strike)) - strike) < 1e-6]
        if not hit:
            raise RuntimeError(f"IBKR: option contract not found: {key}")
        conid = int(hit[0]["conid"])
        c["option"][key] = conid
        self._save_cache()
        return conid

    # ── market data ──
    def snapshot(self, conids: list[int], fields: tuple[str, ...] = QUOTE_FIELDS, retries: int = 2,
                 pause: float | None = None, required: tuple[str, ...] = ("bid", "ask"), batch: int = 50) -> dict[int, dict]:
        """Snapshot for a batch of conids. The first request after (re)subscribing can come back without
        values, so rows missing every `required` field are re-requested a couple of times."""
        out: dict[int, dict] = {}
        pending = sorted(set(conids))
        for attempt in range(retries + 1):
            if not pending:
                break
            for i in range(0, len(pending), batch):
                chunk = pending[i:i + batch]
                rows = self.get("/iserver/marketdata/snapshot", conids=",".join(map(str, chunk)), fields=",".join(fields)) or []
                for r in rows:
                    cid = int(r.get("conid", 0))
                    q = {name: (parse_price(r.get(f)) if name in NUMERIC else r.get(f)) for f, name in FIELDS.items() if f in fields}
                    q["updated"] = r.get("_updated")
                    out[cid] = q
            pending = [c for c in pending if not any((out.get(c) or {}).get(k) is not None for k in required)]
            if pending and attempt < retries:
                time.sleep(self.pause if pause is None else pause)
        return out

    # ── option chain for GEX ──
    def option_months(self, ticker: str) -> list[str]:
        """Month codes IBKR lists under the OPT section of the underlying (e.g. ['NOV26', 'DEC26', ...])."""
        c = self._load_cache()
        key = f"{ticker}|months|{date.today().isoformat()}"
        if key in c.setdefault("chain", {}):
            return c["chain"][key]
        rows = self.get("/iserver/secdef/search", symbol=ticker, name="false", secType="STK") or []
        months: list[str] = []
        for r in rows:
            if r.get("symbol") != ticker:
                continue
            for sct in r.get("sections") or []:
                if sct.get("secType") == "OPT" and sct.get("months"):
                    months = [m for m in str(sct["months"]).split(";") if m]
                    break
            if months:
                break
        c["chain"][key] = months
        self._save_cache()
        return months

    def strikes(self, ticker: str, month: str) -> list[float]:
        data = self.get("/iserver/secdef/strikes", conid=self.underlying_conid(ticker), sectype="OPT", month=month) or {}
        ks = {float(k) for side in ("call", "put") for k in data.get(side) or []}
        return sorted(ks)

    def contracts_at(self, ticker: str, month: str, strike: float) -> list[dict]:
        """All option contracts (every expiry in `month`, both rights) at one strike, from the conid cache when possible."""
        c = self._load_cache()
        key = f"{ticker}|{month}|{strike:g}"
        if key in c.setdefault("chain", {}):
            return c["chain"][key]
        rows = self.get("/iserver/secdef/info", conid=self.underlying_conid(ticker), sectype="OPT", month=month, strike=f"{strike:g}") or []
        if rows and not {str(r.get("right", "")).upper()[:1] for r in rows} >= {"C", "P"}:
            # some gateway versions only answer one right unless asked explicitly
            rows = []
            for right in ("C", "P"):
                rows += self.get("/iserver/secdef/info", conid=self.underlying_conid(ticker), sectype="OPT", month=month,
                                 strike=f"{strike:g}", right=right) or []
        out = []
        for r in rows:
            md, right = str(r.get("maturityDate") or ""), str(r.get("right") or "").upper()[:1]
            if len(md) != 8 or right not in ("C", "P") or r.get("conid") is None:
                continue
            exp = f"{md[:4]}-{md[4:6]}-{md[6:]}"
            out.append({"conid": int(r["conid"]), "expiry": exp, "right": right, "strike": float(r.get("strike") or strike)})
            c["option"][f"{ticker}|{right}|{float(r.get('strike') or strike):g}|{exp}"] = int(r["conid"])
        c["chain"][key] = out
        self._save_cache()
        return out

    def stock_quote(self, ticker: str) -> dict:
        q = self.snapshot([self.underlying_conid(ticker)], fields=("31", "84", "86", "6509"), required=("last", "bid", "ask"))
        return q.get(self.underlying_conid(ticker)) or {}

    def option_chain(self, ticker: str, spot: float, *, until: date, window_pct: float = 0.25, max_strikes: int = 24,
                     max_expiries: int = 6, today: date | None = None) -> list[dict]:
        """Contracts within ±window_pct of spot for every listed expiry from today to `until` (at most max_expiries)."""
        today = today or date.today()
        wanted = [m for m in self.option_months(ticker) if m in set(month_range(today, until))]
        rows: list[dict] = []
        for month in wanted:
            ks = [k for k in self.strikes(ticker, month) if abs(k / spot - 1) <= window_pct]
            ks = sorted(ks, key=lambda k: abs(k - spot))[:max_strikes]
            for k in ks:
                rows += self.contracts_at(ticker, month, k)
        exps = sorted({r["expiry"] for r in rows if today.isoformat() <= r["expiry"] <= until.isoformat()})[:max_expiries]
        return [r for r in rows if r["expiry"] in exps]

    def history(self, conid: int, period: str = "3m", bar: str = "1d") -> list[dict]:
        data = self.get("/iserver/marketdata/history", conid=conid, period=period, bar=bar, outsideRth="false") or {}
        return [{"date": datetime.fromtimestamp(b["t"] / 1000, tz=timezone.utc).date().isoformat(),
                 "o": b.get("o"), "h": b.get("h"), "l": b.get("l"), "c": b.get("c"), "v": b.get("v")}
                for b in data.get("data") or [] if b.get("t") is not None]


# ── adapters used by quotes.py / ta.py ───────────────────────────────────────────────────────────────

_client: Client | None = None


def client() -> Client:
    global _client
    if _client is None:
        _client = Client()
    return _client


def snapshot_quotes(codes: list[str], cli: Client | None = None) -> dict[str, dict]:
    """Futu-style option codes -> {code: {bid, ask, last, ...}} via IBKR. Unresolvable contracts are skipped
    (they surface in decisions.jsonl as 无报价) instead of failing the whole batch."""
    cli = cli or client()
    cli.ensure_auth()
    conid_of: dict[str, int] = {}
    errors: dict[str, str] = {}
    for code in sorted(set(codes)):
        parts = split_code(code)
        if not parts:
            continue
        try:
            conid_of[code] = cli.option_conid(*parts)
        except RuntimeError as e:
            errors[code] = str(e)
    if not conid_of:
        if errors:
            raise RuntimeError(next(iter(errors.values())))
        return {}
    snaps = cli.snapshot(list(conid_of.values()))
    out = {}
    for code, cid in conid_of.items():
        q = snaps.get(cid)
        if q and (q.get("bid") or q.get("ask")):
            out[code] = {"bid": q.get("bid"), "ask": q.get("ask"), "last": q.get("last"),
                         "bid_size": q.get("bid_size"), "ask_size": q.get("ask_size"),
                         "availability": q.get("availability"), "conid": cid, "updated": q.get("updated")}
    return out


def daily_bars(ticker: str, cli: Client | None = None, period: str = "3m") -> list[dict]:
    cli = cli or client()
    cli.ensure_auth()
    return cli.history(cli.underlying_conid(ticker), period=period, bar="1d")


# ── dealer GEX heatmap computed from the IBKR chain ─────────────────────────────────────────────────

def dealer_gex(contracts: list[dict], snaps: dict[int, dict], spot: float) -> list[dict]:
    """One heatmap cell per contract: net dealer GEX in USD per 1% move.
    gamma (per share per $1) × open interest × 100 shares × spot² × 1%; calls +, puts −."""
    cells = []
    for r in contracts:
        q = snaps.get(r["conid"]) or {}
        gamma, oi = q.get("gamma"), q.get("open_interest")
        if gamma is None or oi is None:
            continue
        sign = 1.0 if r["right"] == "C" else -1.0
        cells.append({"strike": r["strike"], "expiration": r["expiry"], "right": r["right"],
                      "gex": round(sign * gamma * oi * 100 * spot * spot * 0.01, 2),
                      "gamma": gamma, "open_interest": oi, "conid": r["conid"]})
    return cells


def spot_price(ticker: str, cli: Client | None = None) -> float | None:
    cli = cli or client()
    q = cli.stock_quote(ticker)
    if q.get("last"):
        return q["last"]
    if q.get("bid") and q.get("ask"):
        return round((q["bid"] + q["ask"]) / 2, 4)
    return None


def gex_snapshot(ticker: str, *, expiry: str | None = None, window_pct: float = 0.25, max_strikes: int = 24,
                 max_expiries: int = 6, horizon_days: int = 45, cli: Client | None = None, today: date | None = None) -> dict:
    """Build a heatmap snapshot in the engine's schema from live IBKR chain data."""
    cli = cli or client()
    cli.ensure_auth()
    today = today or date.today()
    spot = spot_price(ticker, cli)
    if not spot:
        raise RuntimeError(f"IBKR: no spot price for {ticker}")
    until = today + timedelta(days=horizon_days)
    if expiry:
        until = max(until, date.fromisoformat(expiry))
    contracts = cli.option_chain(ticker, spot, until=until, window_pct=window_pct, max_strikes=max_strikes,
                                 max_expiries=max_expiries, today=today)
    if not contracts:
        raise RuntimeError(f"IBKR: empty option chain for {ticker} within ±{window_pct:.0%} up to {until}")
    snaps = cli.snapshot([r["conid"] for r in contracts], fields=CHAIN_FIELDS, required=("gamma", "open_interest"))
    cells = dealer_gex(contracts, snaps, spot)
    return {"ticker": ticker, "spot": spot, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": "ibkr-chain", "horizon": until.isoformat(), "contracts": len(contracts), "priced": len(cells),
            "expirations": sorted({c["expiration"] for c in cells}), "cells": cells}
