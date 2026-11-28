"""Web dashboard tests: state builder + HTTP API on the shipped examples fixture (file sources only)."""
import json
import shutil
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime
from pathlib import Path

from flowbot import config, engine, feed, heatmap, quotes, web

ROOT = Path(__file__).resolve().parent.parent


def seed(sd: Path):
    """Replay the examples/ scenario (t0 open -> t1 -> t2 exits) into a fresh state dir."""
    shutil.copytree(ROOT / "examples" / "state", sd, ignore=shutil.ignore_patterns("ledger.json", "events.jsonl", "decisions.jsonl",
                    "alerts.jsonl", "feed_watermark.json", "f1_shadow", "quotes.json"))
    cfg = config.load(sd / "config.json")
    rd = lambda ch, start: feed.read_inbox(ch, start, inbox=sd / "inbox")
    qf = lambda codes: quotes.file_snapshot(codes, sd / "quotes.json")
    hf = lambda tk: heatmap.file_snapshot(tk, sd / "heatmap")
    bf = lambda tk: json.loads((sd / "daily_bars" / f"{tk}.json").read_text())
    for hhmm, q in (("10:50", "t0"), ("10:55", "t1"), ("11:00", "t2")):
        shutil.copy(ROOT / "examples" / f"quotes_{q}.json", sd / "quotes.json")
        engine.run_once(cfg, sd, now=datetime.fromisoformat(f"2026-10-15T{hhmm}:00-04:00"), force=True,
                        read_fn=rd, quote_fn=qf, heatmap_fn=hf, bars_fn=bf)
    return cfg


class WebStateTest(unittest.TestCase):
    def test_build_state_from_examples(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp) / "state"
            cfg = seed(sd)
            s = web.build_state(cfg, sd)
            self.assertEqual(s["summary"]["n"], 2)
            self.assertAlmostEqual(s["summary"]["equity"], 25_040)
            self.assertEqual([r["n"] for r in s["funnel"]], [8, 5, 5, 3, 2])
            self.assertEqual([p["equity"] for p in s["equity_curve"]], [25_000, 24_680, 25_040])
            self.assertEqual(s["shadow"]["open"], 1)
            self.assertEqual(len(s["decisions"]), 8)
            self.assertEqual(s["decisions"][0]["key"], "META|P|700|2026-12-18")        # newest first
            filled = web.filter_decisions(cfg, sd, stage="filled")
            self.assertEqual(sorted(d["key"] for d in filled), ["MU|C|935|2026-10-19", "NVDA|C|180|2026-11-20"])
            self.assertEqual([d["key"] for d in web.filter_decisions(cfg, sd, q="悬崖")], ["AMD|C|240|2026-11-20"])
            self.assertTrue(any(r["exec"] == "CONFIRMED" for r in s["anchor"]))
            json.dumps(s, default=str)                                                 # must be serialisable

    def test_empty_state_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = web.build_state(config.DEFAULTS, Path(tmp))
            self.assertEqual((s["summary"]["n"], s["summary"]["open"], s["positions"], s["decisions"]), (0, 0, [], []))
            self.assertEqual(s["equity_curve"][0]["equity"], 25_000)
            self.assertIsNone(s["shadow"])


class WebHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sd = Path(cls.tmp.name) / "state"
        cls.cfg = seed(cls.sd)
        cls.srv = web.serve(cls.cfg, cls.sd, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read()

    def test_index_and_api(self):
        st, ct, body = self._get("/")
        self.assertEqual((st, ct.split(";")[0]), (200, "text/html"))
        self.assertIn(b"Flowbot", body)
        st, ct, body = self._get("/api/state")
        self.assertEqual(st, 200)
        s = json.loads(body)
        self.assertEqual(s["summary"]["n"], 2)
        self.assertIn("sources", s)
        st, _, body = self._get("/api/decisions?stage=execution")
        self.assertEqual(sorted(d["key"] for d in json.loads(body)), ["AMD|C|240|2026-11-20", "TSLA|P|400|2026-10-31"])
        st, _, body = self._get("/api/health")
        self.assertTrue(json.loads(body)["ok"])

    def test_404(self):
        try:
            self._get("/nope")
            self.fail("expected 404")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 404)

    def test_run_once_endpoint(self):
        req = urllib.request.Request(self.base + "/api/run-once?force=1", method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            j = json.loads(r.read())
        self.assertTrue(j["ok"], j)
        self.assertIn("NewAlerts=0", j["brief"])                                      # watermark dedupes the inbox
        self.assertEqual(j["result"]["open"], 0)


if __name__ == "__main__":
    unittest.main()
