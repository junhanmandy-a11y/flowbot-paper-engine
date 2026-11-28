"""IBKR Client Portal adapter tests against a local mock gateway (plain HTTP, same JSON shapes as the real API)."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from datetime import date

from flowbot import heatmap, ibkr, quotes

ROOT = Path(__file__).resolve().parent.parent

SEARCH = [{"conid": "9939", "companyHeader": "MICRON TECHNOLOGY INC - NASDAQ", "symbol": "MU", "description": "NASDAQ",
           "sections": [{"secType": "STK"}, {"secType": "OPT", "months": "DEC26;JAN27;FEB27", "exchange": "SMART;CBOE"}]},
          {"conid": "734424283", "symbol": "MUU", "description": "NASDAQ", "sections": [{"secType": "STK"}, {"secType": "OPT"}]}]
INFO = [{"conid": 843607228, "symbol": "MU", "secType": "OPT", "right": "C", "strike": 650.0, "maturityDate": "20261218",
         "desc2": "DEC 18 '26 650 Call"},
        {"conid": 999000001, "symbol": "MU", "secType": "OPT", "right": "C", "strike": 650.0, "maturityDate": "20261224",
         "desc2": "DEC 24 '26 650 Call"}]
STRIKES = [600.0, 620.0, 640.0, 650.0, 660.0, 680.0, 700.0, 900.0]
EXPIRIES = {"DEC26": ["20261218", "20261224"], "JAN27": ["20270115"], "FEB27": ["20270219"]}


def chain_conid(strike: float, md: str, right: str) -> int:
    return 800_000_000 + int(strike) * 1000 + int(md[4:]) * 10 + (0 if right == "C" else 1)


def chain_rows(month: str, strike: float, right: str | None):
    return [{"conid": chain_conid(strike, md, r), "symbol": "MU", "secType": "OPT", "right": r, "strike": strike, "maturityDate": md}
            for md in EXPIRIES.get(month, []) for r in ("C", "P") if right in (None, r)]


HIST = {"data": [{"t": 1764633600000, "o": 640, "c": 645.52, "h": 650, "l": 638, "v": 1000},
                 {"t": 1764547200000, "o": 630, "c": 641.0, "h": 646, "l": 629, "v": 900}]}


class Mock(BaseHTTPRequestHandler):
    calls: list = []
    snapshot_hits = 0
    one_right_only = False

    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        Mock.calls.append(("POST", self.path))
        if self.path.endswith("/iserver/auth/status"):
            return self._send({"authenticated": True, "connected": True, "competing": False})
        self._send({"ok": True})

    def do_GET(self):
        Mock.calls.append(("GET", self.path))
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path.endswith("/iserver/secdef/search"):
            return self._send(SEARCH if qs.get("symbol") == "MU" else [])
        if u.path.endswith("/iserver/secdef/info"):
            if qs.get("conid") != "9939" or qs.get("sectype") != "OPT":
                return self._send([])
            if qs.get("month") == "DEC26" and qs.get("strike") == "650" and qs.get("right") == "C":
                return self._send(INFO)
            if Mock.one_right_only and "right" not in qs:
                return self._send(chain_rows(qs.get("month", ""), float(qs.get("strike", 0)), "C"))
            return self._send(chain_rows(qs.get("month", ""), float(qs.get("strike", 0)), qs.get("right")))
        if u.path.endswith("/iserver/secdef/strikes"):
            ok = qs.get("conid") == "9939" and qs.get("month") in EXPIRIES
            return self._send({"call": STRIKES, "put": STRIKES} if ok else {"call": [], "put": []})
        if u.path.endswith("/iserver/marketdata/snapshot"):
            Mock.snapshot_hits += 1
            conids = qs["conids"].split(",")
            if Mock.snapshot_hits == 1:                           # first request only primes the subscription
                return self._send([{"conid": int(c), "_updated": 1} for c in conids])
            rows = []
            for c in conids:
                cid = int(c)
                if cid == 843607228:
                    rows.append({"conid": cid, "_updated": 1795803268000, "31": "C55.00", "84": "54.30", "86": "60.35",
                                 "88": "1", "85": "3", "6509": "RB"})
                elif cid == 9939:
                    rows.append({"conid": cid, "_updated": 3, "31": "645.52", "84": "645.00", "86": "645.59", "6509": "RB"})
                elif cid >= 800_000_000:                               # synthetic chain contract: gamma + OI
                    put = cid % 2 == 1
                    rows.append({"conid": cid, "_updated": 4, "84": "10.0", "86": "10.4", "7308": "-0.45" if put else "0.52",
                                 "7309": "0.002855", "7638": "1,000" if put else "2,046", "7089": "15"})
                else:
                    rows.append({"conid": cid, "_updated": 2})
            return self._send(rows)
        if u.path.endswith("/iserver/marketdata/history"):
            return self._send(HIST if qs.get("conid") == "9939" else {"data": []})
        self._send({"error": "not found"}, 404)


class IbkrTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Mock)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}/v1/api"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        Mock.calls, Mock.snapshot_hits, Mock.one_right_only = [], 0, False
        self.tmp = tempfile.TemporaryDirectory()
        self.cli = ibkr.Client(self.base, verify_ssl=False, cache_path=Path(self.tmp.name) / "conids.json")
        self.cli.pause = 0

    def tearDown(self):
        self.tmp.cleanup()

    def test_helpers(self):
        self.assertEqual(ibkr.month_code("2026-12-18"), "DEC26")
        self.assertEqual(ibkr.month_code("2027-01-15"), "JAN27")
        self.assertEqual(ibkr.split_code("US.MU261218C650000"), ("MU", "C", 650.0, "2026-12-18"))
        self.assertEqual(ibkr.split_code("US.ARM261002C277500"), ("ARM", "C", 277.5, "2026-10-02"))
        self.assertIsNone(ibkr.split_code("garbage"))
        self.assertEqual(ibkr.parse_price("C55.00"), 55.0)
        self.assertEqual(ibkr.parse_price("54.300000000000004"), 54.3)
        self.assertEqual(ibkr.parse_price(12), 12.0)
        self.assertEqual(ibkr.parse_price("2,046"), 2046.0)
        self.assertEqual(ibkr.parse_price("1.5K"), 1500.0)
        self.assertEqual(ibkr.month_range(date(2026, 11, 28), date(2027, 1, 12)), ["NOV26", "DEC26", "JAN27"])
        self.assertIsNone(ibkr.parse_price(""))
        self.assertIsNone(ibkr.parse_price(None))

    def test_contract_resolution_is_cached(self):
        self.assertEqual(self.cli.underlying_conid("MU"), 9939)
        self.assertEqual(self.cli.option_conid("MU", "C", 650.0, "2026-12-18"), 843607228)
        n = len(Mock.calls)
        self.assertEqual(self.cli.option_conid("MU", "C", 650.0, "2026-12-18"), 843607228)
        self.assertEqual(len(Mock.calls), n)                                   # served from cache
        fresh = ibkr.Client(self.base, verify_ssl=False, cache_path=self.cli.cache_path)
        self.assertEqual(fresh.option_conid("MU", "C", 650.0, "2026-12-18"), 843607228)
        self.assertEqual(len(Mock.calls), n)                                   # persisted on disk
        with self.assertRaises(RuntimeError):
            self.cli.option_conid("MU", "C", 650.0, "2026-12-31")              # month exists, maturity does not
        with self.assertRaises(RuntimeError):
            self.cli.underlying_conid("ZZZZ")

    def test_snapshot_retries_until_prices_arrive(self):
        q = self.cli.snapshot([843607228], pause=0)
        self.assertEqual(Mock.snapshot_hits, 2)
        self.assertEqual((q[843607228]["bid"], q[843607228]["ask"], q[843607228]["last"]), (54.3, 60.35, 55.0))
        self.assertEqual(q[843607228]["availability"], "RB")

    def test_snapshot_quotes_adapter_and_missing_contract(self):
        codes = ["US.MU261218C650000", "US.MU261231C650000", "US.MU261218C650000"]
        out = ibkr.snapshot_quotes(codes, cli=self.cli)
        self.assertEqual(list(out), ["US.MU261218C650000"])                   # unresolvable contract skipped, not fatal
        self.assertAlmostEqual(quotes.spread_pct(out["US.MU261218C650000"]), (60.35 - 54.3) / ((60.35 + 54.3) / 2))
        self.assertEqual(Mock.calls[0], ("POST", "/v1/api/iserver/auth/status"))

    def test_all_unresolvable_raises(self):
        with self.assertRaises(RuntimeError):
            ibkr.snapshot_quotes(["US.MU261231C650000"], cli=self.cli)

    def test_spot_price_from_stock_snapshot(self):
        self.assertEqual(ibkr.spot_price("MU", cli=self.cli), 645.52)
        self.assertEqual(quotes.file_spot.__name__, "file_spot")                          # dispatch table sanity
        self.assertIs(quotes.SPOT_SOURCES["ibkr"], quotes.ibkr_spot)

    def test_cli_spot_through_ibkr_source(self):
        env = {**os.environ, "FLOWBOT_QUOTES": "ibkr", "IBKR_BASE_URL": self.base, "FLOWBOT_STATE": self.tmp.name}
        env.pop("FLOWBOT_SPOT", None)                                                     # defaults to the quote source
        r = subprocess.run([sys.executable, "-m", "flowbot", "spot", "mu"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("MU  spot 645.52  source=ibkr", r.stdout)

    def test_daily_bars(self):
        bars = ibkr.daily_bars("MU", cli=self.cli)
        self.assertEqual([b["date"] for b in bars], ["2025-12-02", "2025-12-01"])
        self.assertEqual(bars[0]["c"], 645.52)

    def test_cli_quote_through_ibkr_source(self):
        env = {**os.environ, "FLOWBOT_QUOTES": "ibkr", "IBKR_BASE_URL": self.base, "FLOWBOT_STATE": self.tmp.name}
        r = subprocess.run([sys.executable, "-m", "flowbot", "quote", "MU", "C", "650", "2026-12-18"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("bid 54.3  ask 60.35  last 55.0", r.stdout)
        self.assertIn("source=ibkr", r.stdout)
        r = subprocess.run([sys.executable, "-m", "flowbot", "quote", "MU", "C", "650", "2026-12-31"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        self.assertIn("无报价", r.stdout + r.stderr)

    # ── dealer GEX from the chain ──
    def test_dealer_gex_formula_and_sign(self):
        spot = 645.52
        contracts = [{"conid": 1, "expiry": "2026-12-18", "right": "C", "strike": 650.0},
                     {"conid": 2, "expiry": "2026-12-18", "right": "P", "strike": 650.0},
                     {"conid": 3, "expiry": "2026-12-18", "right": "C", "strike": 660.0}]
        snaps = {1: {"gamma": 0.002855, "open_interest": 2046}, 2: {"gamma": 0.002855, "open_interest": 1000}, 3: {"gamma": None, "open_interest": 5}}
        cells = ibkr.dealer_gex(contracts, snaps, spot)
        self.assertEqual([c["strike"] for c in cells], [650.0, 650.0])                 # unpriced contract dropped
        self.assertAlmostEqual(cells[0]["gex"], 0.002855 * 2046 * 100 * spot ** 2 * 0.01, places=1)
        self.assertLess(cells[1]["gex"], 0)
        self.assertAlmostEqual(cells[0]["gex"] / cells[1]["gex"], -2.046, places=3)

    def test_gex_snapshot_from_chain(self):
        today = date(2026, 11, 28)
        snap = ibkr.gex_snapshot("MU", cli=self.cli, today=today, max_strikes=4)
        self.assertEqual(snap["spot"], 645.52)
        self.assertEqual(snap["expirations"], ["2026-12-18", "2026-12-24"])           # JAN27 is beyond the 45-day horizon
        strikes = sorted({c["strike"] for c in snap["cells"]})
        self.assertEqual(strikes, [620.0, 640.0, 650.0, 660.0])                       # nearest 4 inside ±25%, 900 excluded
        self.assertEqual(len(snap["cells"]), 4 * 2 * 2)                               # strikes × expiries × rights
        self.assertEqual(snap["source"], "ibkr-chain")
        agg = heatmap.per_strike(snap["cells"], "2026-12-18")
        self.assertTrue(all(v > 0 for v in agg.values()))                              # call OI 2046 > put OI 1000 -> net positive
        f = heatmap.features(snap, right="C", strike=650.0, expiry="2026-12-18")
        self.assertTrue(f["ok"])
        self.assertIn("GEX", f["label"])
        # alert expiry beyond the horizon extends it
        snap2 = ibkr.gex_snapshot("MU", cli=self.cli, today=today, max_strikes=4, expiry="2027-01-15")
        self.assertIn("2027-01-15", snap2["expirations"])
        self.assertEqual(snap2["horizon"], "2027-01-15")

    def test_chain_falls_back_to_per_right_queries_and_caches(self):
        Mock.one_right_only = True
        rows = self.cli.contracts_at("MU", "DEC26", 650.0)
        self.assertEqual(sorted({r["right"] for r in rows}), ["C", "P"])
        n = len(Mock.calls)
        self.cli.contracts_at("MU", "DEC26", 650.0)
        self.assertEqual(len(Mock.calls), n)                                           # chain index cached
        self.assertEqual(self.cli.option_conid("MU", "P", 650.0, "2026-12-24"), chain_conid(650.0, "20261224", "P"))
        self.assertEqual(len(Mock.calls), n)                                           # conid filled from the chain walk

    def test_fetch_snapshot_ibkr_source_caches_and_extends_horizon(self):
        import flowbot.ibkr as mod
        old = mod._client
        mod._client = self.cli
        try:
            cache = Path(self.tmp.name) / "heatmap"
            s1 = heatmap.fetch_snapshot("MU", cache, 600, expiry="2026-12-18", source="ibkr", opts={"max_strikes": 2})
            self.assertTrue((cache / "MU.json").exists())
            n = len(Mock.calls)
            s2 = heatmap.fetch_snapshot("MU", cache, 600, expiry="2026-12-18", source="ibkr", opts={"max_strikes": 2})
            self.assertEqual((len(Mock.calls), s2["generated_at"]), (n, s1["generated_at"]))       # served from cache
            s3 = heatmap.fetch_snapshot("MU", cache, 600, expiry="2027-02-19", source="ibkr", opts={"max_strikes": 2})
            self.assertGreater(len(Mock.calls), n)                                                   # horizon too short -> rebuilt
            self.assertIn("2027-02-19", s3["expirations"])
        finally:
            mod._client = old

    def test_cli_gex_through_ibkr_source(self):
        env = {**os.environ, "FLOWBOT_HEATMAP": "ibkr", "IBKR_BASE_URL": self.base, "FLOWBOT_STATE": self.tmp.name}
        r = subprocess.run([sys.executable, "-m", "flowbot", "gex", "MU", "--expiry", "2026-12-18", "--strike", "650"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("spot 645.52", r.stdout)
        self.assertIn("source=ibkr-chain", r.stdout)
        self.assertIn("GEX", r.stdout)

    def test_unreachable_gateway_is_a_clean_error(self):
        dead = ibkr.Client("http://127.0.0.1:9/v1/api", timeout=1, verify_ssl=False, cache_path=Path(self.tmp.name) / "x.json")
        with self.assertRaises(RuntimeError) as cm:
            dead.status()
        self.assertIn("unreachable", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
