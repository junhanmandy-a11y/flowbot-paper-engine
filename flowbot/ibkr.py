"""Interactive Brokers read-only market data via the Client Portal Gateway REST API (stdlib only).

The gateway runs locally (default https://localhost:5000, self-signed cert); you log in once per day in the
browser it opens. Nothing here places, modifies or cancels orders: only /iserver/secdef/*, /iserver/marketdata/*
and /iserver/auth/status are used.

Resolution path for an alert contract  (MU, C, 650, 2026-12-18):
  /iserver/secdef/search?symbol=MU            -> underlying conid (9939)
  /iserver/secdef/info?conid=9939&sectype=OPT&month=DEC26&strike=650&right=C   -> option conid by maturityDate
  /iserver/marketdata/snapshot?conids=...&fields=31,84,86,88,85,6509            -> bid / ask / last

Option conids are cached in STATE/ibkr_conids.json so a live loop only hits snapshot endpoints.
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import config

FIELDS = {"31": "last", "84": "bid", "86": "ask", "88": "bid_size", "85": "ask_size", "6509": "availability"}
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
CODE = re.compile(r"US\.([A-Z.]+?)(\d{6})([CP])(\d+)$")
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def month_code(expiry: str) -> str:
    """2026-12-18 -> DEC26 (the `month` parameter of /iserver/secdef/*)."""
    return f"{MONTHS[int(expiry[5:7]) - 1]}{expiry[2:4]}"


def parse_price(v) -> float | None:
    """Snapshot prices arrive as strings, sometimes prefixed (C = prior close, H = halted): 'C55.00' -> 55.0."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    m = _NUM.search(str(v))
    return round(float(m.group()), 6) if m else None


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
    def snapshot(self, conids: list[int], fields: tuple[str, ...] = tuple(FIELDS), retries: int = 2,
                 pause: float = 0.6) -> dict[int, dict]:
        """Snapshot for a batch of conids. The first request after (re)subscribing can come back without
        prices, so missing fields are re-requested a couple of times."""
        out: dict[int, dict] = {}
        pending = sorted(set(conids))
        for attempt in range(retries + 1):
            if not pending:
                break
            rows = self.get("/iserver/marketdata/snapshot", conids=",".join(map(str, pending)), fields=",".join(fields)) or []
            for r in rows:
                cid = int(r.get("conid", 0))
                q = {name: (parse_price(r.get(f)) if name in ("last", "bid", "ask", "bid_size", "ask_size") else r.get(f))
                     for f, name in FIELDS.items() if f in fields}
                q["updated"] = r.get("_updated")
                out[cid] = q
            pending = [c for c in pending if not (out.get(c) or {}).get("bid") and not (out.get(c) or {}).get("ask")]
            if pending and attempt < retries:
                time.sleep(pause)
        return out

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
