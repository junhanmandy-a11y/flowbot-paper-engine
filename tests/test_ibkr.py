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

from flowbot import ibkr, quotes

ROOT = Path(__file__).resolve().parent.parent

SEARCH = [{"conid": "9939", "companyHeader": "MICRON TECHNOLOGY INC - NASDAQ", "symbol": "MU", "description": "NASDAQ",
           "sections": [{"secType": "STK"}, {"secType": "OPT", "months": "DEC26;JAN27", "exchange": "SMART;CBOE"}]},
          {"conid": "734424283", "symbol": "MUU", "description": "NASDAQ", "sections": [{"secType": "STK"}, {"secType": "OPT"}]}]
INFO = [{"conid": 843607228, "symbol": "MU", "secType": "OPT", "right": "C", "strike": 650.0, "maturityDate": "20261218",
         "desc2": "DEC 18 '26 650 Call"},
        {"conid": 999000001, "symbol": "MU", "secType": "OPT", "right": "C", "strike": 650.0, "maturityDate": "20261224",
         "desc2": "DEC 24 '26 650 Call"}]
HIST = {"data": [{"t": 1764633600000, "o": 640, "c": 645.52, "h": 650, "l": 638, "v": 1000},
                 {"t": 1764547200000, "o": 630, "c": 641.0, "h": 646, "l": 629, "v": 900}]}


class Mock(BaseHTTPRequestHandler):
    calls: list = []
    snapshot_hits = 0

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
            ok = qs == {"conid": "9939", "sectype": "OPT", "month": "DEC26", "strike": "650", "right": "C"}
            return self._send(INFO if ok else [])
        if u.path.endswith("/iserver/marketdata/snapshot"):
            Mock.snapshot_hits += 1
            conids = qs["conids"].split(",")
            if Mock.snapshot_hits == 1:                           # first request only primes the subscription
                return self._send([{"conid": int(c), "_updated": 1} for c in conids])
            rows = []
            for c in conids:
                if c == "843607228":
                    rows.append({"conid": 843607228, "_updated": 1795803268000, "31": "C55.00", "84": "54.30", "86": "60.35",
                                 "88": "1", "85": "3", "6509": "RB"})
                else:
                    rows.append({"conid": int(c), "_updated": 2})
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
        Mock.calls, Mock.snapshot_hits = [], 0
        self.tmp = tempfile.TemporaryDirectory()
        self.cli = ibkr.Client(self.base, verify_ssl=False, cache_path=Path(self.tmp.name) / "conids.json")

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

    def test_unreachable_gateway_is_a_clean_error(self):
        dead = ibkr.Client("http://127.0.0.1:9/v1/api", timeout=1, verify_ssl=False, cache_path=Path(self.tmp.name) / "x.json")
        with self.assertRaises(RuntimeError) as cm:
            dead.status()
        self.assertIn("unreachable", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
