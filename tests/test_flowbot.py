import json
import shutil
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flowbot import anchor, config, engine, f1_shadow, feed, heatmap, market_days as md, quotes, strategy, ta
from flowbot.__main__ import brief, cmd_report
from flowbot.paper import Ledger

ET = ZoneInfo("America/New_York")
CFG = config._merge(config.DEFAULTS, {"portfolio": {"entry_end": "16:00"}})
ROOT = Path(__file__).resolve().parent.parent


def msg(desc, ts="2026-10-15T14:00:00+00:00", mid="1"):
    return {"id": mid, "timestamp": ts, "content": "", "embeds": [{"description": desc}]}


def alert(**kw):
    a = {"event_id": "e1", "ticker": "MU", "right": "C", "strike": 935.0, "expiry": "2026-10-19", "dte": 4,
         "premium_usd": 1.7e6, "avg_price": 12.45, "ts_et": "2026-10-15T11:44:30-04:00"}
    a.update(kw)
    return a


class FeedTest(unittest.TestCase):
    def test_parse_flow_embed(self):
        a = feed.parse_message(msg("ARM 277.5 C 2026-10-02\n$331K AVG$11.88 14DTE"))[0]
        self.assertEqual((a["ticker"], a["strike"], a["right"], a["expiry"]), ("ARM", 277.5, "C", "2026-10-02"))
        self.assertEqual((a["premium_usd"], a["avg_price"], a["dte"]), (331000, 11.88, 14))
        self.assertEqual(a["ts_et"][11:16], "10:00")

    def test_single_letter_ticker_millions_and_content_field(self):
        a = feed.parse_message(msg("C 110 C 2026-12-18\n$1.5M AVG$14.95 64DTE"))[0]
        self.assertEqual((a["ticker"], a["premium_usd"]), ("C", 1.5e6))
        m = {"id": "9", "timestamp": "2026-10-15T14:00:00Z", "content": "BRK.B 500 P 2026-11-20\n$2.2M AVG$9.10 36DTE"}
        self.assertEqual(feed.parse_message(m)[0]["ticker"], "BRK.B")

    def test_chatter_ignored(self):
        self.assertEqual(feed.parse_message(msg("55M了")), [])

    def test_inbox_reader_and_ingest_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            (sd / "inbox").mkdir()
            (sd / "inbox" / "a.json").write_text(json.dumps([msg("MU 935 C 2026-10-19\n$1.7M AVG$12.45 4DTE", mid="1"),
                                                             msg("old", ts="2026-10-01T14:00:00+00:00", mid="0")]))
            now = datetime.fromisoformat("2026-10-15T14:05:00+00:00")
            rd = lambda ch, start: feed.read_inbox(ch, start, inbox=sd / "inbox")
            new = feed.ingest(sd, now=now, read=rd)
            self.assertEqual([a["ticker"] for a in new], ["MU"])
            self.assertEqual(feed.ingest(sd, now=now, read=rd), [])     # watermark + recent_ids dedupe
            self.assertEqual(len((sd / "alerts.jsonl").read_text().splitlines()), 1)


class QuoteTest(unittest.TestCase):
    def test_codes(self):
        self.assertEqual(quotes.option_code("MU", "C", 935.0, "2026-10-19"), "US.MU261019C935000")
        self.assertEqual(quotes.occ("US.SPXW261021P7715000"), "SPXW261021P07715000")
        self.assertEqual(quotes.option_code("ARM", "C", 277.5, "2026-10-02"), "US.ARM261002C277500")

    def test_file_spot_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "spots.json"
            p.write_text(json.dumps({"MU": 931.0, "AMD": {"last": 236.0}, "TSLA": {"bid": 411.9, "ask": 412.1}, "X": {}}))
            self.assertEqual(quotes.file_spot("MU", p), 931.0)
            self.assertEqual(quotes.file_spot("AMD", p), 236.0)
            self.assertEqual(quotes.file_spot("TSLA", p), 412.0)
            self.assertIsNone(quotes.file_spot("X", p))
            self.assertIsNone(quotes.file_spot("NOPE", p))
            with self.assertRaises(RuntimeError):
                quotes.file_spot("MU", Path(tmp) / "missing.json")

    def test_file_source_accepts_futu_or_occ_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "quotes.json"
            p.write_text(json.dumps({"US.MU261019C935000": {"bid": 1, "ask": 1.1}, "NVDA261120C00180000": {"bid": 2, "ask": 2.1}}))
            q = quotes.file_snapshot(["US.MU261019C935000", "US.NVDA261120C180000", "US.X261120C1000"], p)
            self.assertEqual(set(q), {"US.MU261019C935000", "US.NVDA261120C180000"})
            self.assertAlmostEqual(quotes.spread_pct(q["US.MU261019C935000"]), 0.1 / 1.05)


class FilterTest(unittest.TestCase):
    f = CFG["filter"]

    def test_valid_trade_passes(self):
        self.assertIsNone(strategy.hard_filter(alert(), self.f))

    def test_rejections(self):
        self.assertIn("单价", strategy.hard_filter(alert(avg_price=1.5), self.f))
        self.assertIn("DTE", strategy.hard_filter(alert(dte=1), self.f))
        self.assertIn("DTE", strategy.hard_filter(alert(dte=121), self.f))
        self.assertIn("权利金", strategy.hard_filter(alert(premium_usd=150e3), self.f))
        self.assertEqual(strategy.hard_filter(alert(ticker="SPXW"), self.f), "黑名单")
        self.assertEqual(strategy.hard_filter(alert(ts_et="2026-10-15T16:00:30-04:00"), self.f), "时段外")

    def test_stale_alert(self):
        self.assertIn("已过", strategy.hard_filter(alert(), self.f, now_et=datetime(2026, 10, 15, 11, 55, tzinfo=ET)))
        self.assertIsNone(strategy.hard_filter(alert(), self.f, now_et=datetime(2026, 10, 15, 11, 48, tzinfo=ET)))


class ExecutionTest(unittest.TestCase):
    x = CFG["execution"]

    def test_fill_at_ask_not_alert_avg(self):
        self.assertEqual(strategy.execution_gate(alert(), {"bid": 12.3, "ask": 12.6}, self.x), (None, 12.6))

    def test_wide_spread_chase_and_missing_quote(self):
        self.assertIn("价差", strategy.execution_gate(alert(), {"bid": 11.0, "ask": 13.0}, self.x)[0])
        self.assertIn("追高", strategy.execution_gate(alert(), {"bid": 14.2, "ask": 14.4}, self.x)[0])
        self.assertEqual(strategy.execution_gate(alert(), None, self.x)[0], "无报价")
        self.assertEqual(strategy.execution_gate(alert(), {"bid": None, "ask": 12.6}, self.x)[0], "无报价")

    def test_sizing(self):
        self.assertEqual(strategy.size(12.6, 1500), 1)
        self.assertEqual(strategy.size(6.2, 1500), 2)
        self.assertEqual(strategy.size(16.0, 1500), 0)


class ExitTest(unittest.TestCase):
    e = CFG["exit"]

    def pos(self, **kw):
        p = {"entry": 10.0, "peak": 10.0, "expiry": "2026-11-20", "opened_at": "2026-10-15T10:00:00-04:00"}
        p.update(kw)
        return p

    def test_hard_stop(self):
        self.assertEqual(strategy.exit_signal(self.pos(), 7.9, date(2026, 10, 16), self.e), "hard_stop")
        self.assertIsNone(strategy.exit_signal(self.pos(), 8.1, date(2026, 10, 16), self.e))

    def test_hard_stop_needs_two_confirmations_and_resets(self):
        p = self.pos()
        self.assertIsNone(strategy.confirm_exit(p, "hard_stop"))
        self.assertIsNone(strategy.confirm_exit(p, None))            # quote recovered -> counter reset
        self.assertIsNone(strategy.confirm_exit(p, "hard_stop"))
        self.assertEqual(strategy.confirm_exit(p, "hard_stop"), "hard_stop")
        self.assertEqual(strategy.confirm_exit(self.pos(), "trailing_stop"), "trailing_stop")   # profit exits are immediate

    def test_trailing_50_20pp(self):
        d = date(2026, 10, 16)
        self.assertIsNone(strategy.exit_signal(self.pos(peak=14.5), 11.0, d, self.e))          # not armed (<+50%)
        self.assertIsNone(strategy.exit_signal(self.pos(peak=15.5), 13.6, d, self.e))
        self.assertEqual(strategy.exit_signal(self.pos(peak=15.5), 13.4, d, self.e), "trailing_stop")
        self.assertEqual(strategy.exit_signal(self.pos(peak=30.0), 27.9, d, self.e), "trailing_stop")
        self.assertIsNone(strategy.exit_signal(self.pos(peak=30.0), 28.5, d, self.e))
        self.assertAlmostEqual(strategy.trail_stop_price(self.pos(peak=15.5), self.e), 13.5)   # peak +55% -> 55-20 = 35pp
        self.assertAlmostEqual(strategy.trail_stop_price(self.pos(peak=15.0), self.e), 13.0)   # 50pp-20pp=30pp -> floor

    def test_trailing_pct_mode(self):
        e = {**self.e, "trail_mode": "pct", "trail_activate_pct": 0.40}
        d = date(2026, 10, 16)
        self.assertEqual(strategy.exit_signal(self.pos(peak=30.0), 23.9, d, e), "trailing_stop")
        self.assertIsNone(strategy.exit_signal(self.pos(peak=30.0), 24.5, d, e))

    def test_time_and_dte_exit(self):
        self.assertEqual(strategy.exit_signal(self.pos(), 10, date(2026, 10, 29), self.e), "time_exit")
        self.assertEqual(strategy.exit_signal(self.pos(expiry="2026-10-17"), 10, date(2026, 10, 16), self.e), "dte_exit")


class HeatmapTest(unittest.TestCase):
    def snap(self, cells, spot=100.0):
        return {"spot": spot, "cells": [{"strike": k, "expiration": "2026-10-23", "gex": g} for k, g in cells]}

    def test_springboard_and_wall(self):
        f = heatmap.features(self.snap([(98, 5e6), (104, -2e6), (110, 3e5)]), right="C", strike=105, expiry="2026-10-23")
        self.assertEqual((f["structure"], f["dominant"]["sign"], f["dominant"]["side"]), ("跳板", "+", "下"))
        self.assertEqual(f["label"], "GEX 跳板结构 | 主导墙+下 | 路径薄")

    def test_cliff_penalises_calls(self):
        f = heatmap.features(self.snap([(102, 5e6), (96, -3e6)]), right="C", strike=105, expiry="2026-10-23")
        self.assertEqual(f["structure"], "悬崖")
        self.assertLess(f["score"], 1)

    def test_thick_path_to_negative_wall(self):
        f = heatmap.features(self.snap([(103, -6e6), (102, 3e6), (90, 1e6)]), right="C", strike=110, expiry="2026-10-23")
        self.assertEqual((f["dominant"]["sign"], f["dominant"]["side"], f["path"]), ("-", "上", "路径厚"))

    def test_normalise_raw_api_schema_and_missing_spot(self):
        raw = {"data": {"spot_usd": 100.0, "generated_at": "2026-10-15T14:45:00Z",
                        "cells": [{"strike_usd": 98, "expiration": "2026-10-23", "net_dealer_gex_usd": 5e6}]}}
        s = heatmap.normalise("X", raw)
        self.assertEqual((s["spot"], s["cells"][0]["gex"]), (100.0, 5e6))
        self.assertFalse(heatmap.features({"spot": None, "cells": []}, right="C", strike=1, expiry="2026-10-23")["ok"])

    def test_staleness(self):
        now = datetime.fromisoformat("2026-10-15T15:00:00+00:00").timestamp()
        self.assertIsNone(heatmap.stale("2026-10-15T14:50:00Z", now))
        self.assertIn("延迟", heatmap.stale("2026-10-15T14:40:00Z", now))
        self.assertIsNone(heatmap.next_due("2026-10-15T14:00:00Z", now))     # no longer live
        self.assertAlmostEqual(heatmap.next_due("2026-10-15T14:55:00Z", now), now - 300 + 610)


class CalendarTest(unittest.TestCase):
    def test_holidays_and_half_days(self):
        self.assertFalse(md.is_trading_day(date(2026, 11, 26)))
        self.assertFalse(md.is_trading_day(date(2026, 11, 28)))                    # Saturday
        self.assertTrue(engine.in_rth(datetime(2026, 11, 27, 12, 59, tzinfo=ET)))
        self.assertFalse(engine.in_rth(datetime(2026, 11, 27, 13, 0, tzinfo=ET)))
        self.assertEqual(md.flat_by(date(2026, 11, 27), "15:50"), "12:50")
        self.assertEqual(md.flat_by(date(2026, 11, 30), "15:50"), "15:50")
        self.assertIsNone(md.flat_by(date(2026, 11, 30), None))
        self.assertEqual(md.next_trading_day(date(2026, 11, 25)), date(2026, 11, 27))
        self.assertTrue(md.last_of_week(date(2026, 11, 27)))


BARS = [{"date": f"2026-09-{d:02d}", "c": 1000.0} for d in range(1, 21)] + \
       [{"date": f"2026-10-{d:02d}", "c": c} for d, c in zip((8, 9, 12, 13, 14), (980, 960, 940, 925, 910))]
HM = {"spot": 931.0, "generated_at": "2026-10-15T15:40:00Z", "cells": [{"strike": 900, "expiration": "2026-10-19", "gex": 5e7}]}
Q = lambda bid, ask: (lambda codes: {c: {"bid": bid, "ask": ask} for c in codes})


class TaAnchorTest(unittest.TestCase):
    def test_style_uses_prior_closes_only(self):
        s = ta.style(BARS + [{"date": "2026-10-15", "c": 5000.0}], "C", date(2026, 10, 15))
        self.assertEqual(s["score"], 2)                       # today's close must be ignored
        self.assertEqual(anchor.daily_trend(s), "Bearish")
        self.assertFalse(ta.style(BARS[:10], "C", date(2026, 10, 15))["ok"])

    def test_remaining_room_to_wall(self):
        snap = {"spot": 100.0, "cells": [{"strike": 100.5, "expiration": "2026-10-23", "gex": 9e6}]}
        now = datetime(2026, 10, 15, 10, 0, tzinfo=ET)
        r = anchor.remaining(snap, "C", 10, now, CFG["exit"], CFG["anchor"], expiry="2026-10-23")
        self.assertFalse(r["ok"])
        self.assertIn("前方正墙", r["why"])
        r = anchor.remaining(snap, "P", 10, now, CFG["exit"], CFG["anchor"], expiry="2026-10-23")
        self.assertTrue(r["ok"])
        late = anchor.remaining(None, "C", 2, datetime(2026, 10, 15, 15, 0, tzinfo=ET), CFG["exit"], CFG["anchor"])
        self.assertFalse(late["ok"])


class EngineTest(unittest.TestCase):
    def test_after_cutoff_alert_is_scored_but_not_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            out = engine.evaluate([alert()], config.DEFAULTS, lg, sd, datetime(2026, 10, 15, 11, 45, tzinfo=ET),
                                  quote_fn=Q(12.4, 12.6), heatmap_fn=lambda tk: HM, bars_fn=lambda tk: BARS)
            self.assertEqual((out[0]["action"], out[0]["stage"]), ("REJECT", "portfolio"))
            self.assertIn("只学习", out[0]["reason"])
            self.assertTrue(out[0]["heatmap"]["ok"])
            self.assertEqual((out[0]["exec_state"], out[0]["trend_state"]), ("WAIT", "Bearish"))
            self.assertEqual(lg.open, [])
            self.assertEqual(len((sd / "decisions.jsonl").read_text().splitlines()), 1)

    def test_evaluate_and_mark_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            now = datetime(2026, 10, 15, 11, 45, tzinfo=ET)
            out = engine.evaluate([alert(), alert(event_id="e2", avg_price=1.0)], CFG, lg, sd, now,
                                  quote_fn=Q(12.4, 12.6), heatmap_fn=lambda tk: HM, bars_fn=lambda tk: BARS)
            self.assertEqual([o["action"] for o in out], ["OPEN", "REJECT"])
            self.assertEqual(out[0]["style"]["score"], 2)
            self.assertEqual(out[0]["exec_state"], "CONFIRMED")
            self.assertEqual(lg.open[0]["qty"], 1)
            self.assertEqual(engine.mark(CFG, lg, now, quote_fn=Q(9.5, 9.7)), [])       # 1st breach only
            closed = engine.mark(CFG, lg, now, quote_fn=Q(9.5, 9.7))
            self.assertEqual(closed[0]["reason"], "hard_stop")
            self.assertAlmostEqual(lg.d["cash"], 25_000 - 1260 + 950)

    def test_eod_flat_and_half_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            lg.buy(alert(expiry="2026-12-18"), "k", 10.0, 1, datetime(2026, 11, 27, 10, 0, tzinfo=ET), None)
            self.assertEqual(engine.mark(CFG, lg, datetime(2026, 11, 27, 12, 49, tzinfo=ET), quote_fn=Q(10.5, 10.7)), [])
            closed = engine.mark(CFG, lg, datetime(2026, 11, 27, 12, 50, tzinfo=ET), quote_fn=Q(10.5, 10.7))
            self.assertEqual((closed[0]["reason"], closed[0]["exit"]), ("eod_flat", 10.5))

    def test_soft_heatmap_gate_and_duplicate_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            cfg = config._merge(CFG, {"heatmap": {"gate": "soft", "min_score": 1}})
            cliff = {"spot": 100.0, "generated_at": "2026-10-15T15:40:00Z",
                     "cells": [{"strike": 102, "expiration": "2026-10-23", "gex": 5e6}, {"strike": 96, "expiration": "2026-10-23", "gex": -3e6}]}
            now = datetime(2026, 10, 15, 11, 45, tzinfo=ET)
            out = engine.evaluate([alert(), alert(event_id="e2")], cfg, lg, sd, now, quote_fn=Q(12.4, 12.6),
                                  heatmap_fn=lambda tk: cliff, bars_fn=lambda tk: BARS, now_ts=now.timestamp())
            self.assertEqual([(o["stage"], o["action"]) for o in out], [("heatmap", "REJECT"), ("filter", "REJECT")])
            self.assertEqual(out[1]["reason"], "同合约已做过")

    def test_independent_spot_overrides_heatmap_spot(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            now = datetime(2026, 10, 15, 11, 0, tzinfo=ET)
            cliff = {"spot": 100.0, "cells": [{"strike": 102, "expiration": "2026-10-23", "gex": 5e6}, {"strike": 110, "expiration": "2026-10-23", "gex": -3e6}]}
            # heatmap says spot 100 (positive node above -> unordered); an independent spot of 104 puts it just below -> springboard
            out = engine.evaluate([alert(expiry="2026-10-23", dte=8)], CFG, lg, sd, now, quote_fn=Q(12.4, 12.6),
                                  heatmap_fn=lambda tk: cliff, bars_fn=lambda tk: BARS, spot_fn=lambda tk: 104.0)
            self.assertEqual(out[0]["spot"], {"value": 104.0, "source": config.SPOT_SOURCE})
            self.assertEqual((out[0]["heatmap"]["spot"], out[0]["heatmap"]["structure"]), (104.0, "跳板"))
            # spot source failing -> fall back to the heatmap's own spot, and say so
            out = engine.evaluate([alert(event_id="e2", expiry="2026-10-23", dte=8, strike=940.0)], CFG, lg, sd, now, quote_fn=Q(12.4, 12.6),
                                  heatmap_fn=lambda tk: cliff, bars_fn=lambda tk: BARS, spot_fn=lambda tk: (_ for _ in ()).throw(RuntimeError("down")))
            self.assertEqual(out[0]["spot"], {"value": 100.0, "source": "heatmap"})
            self.assertEqual(out[0]["heatmap"]["structure"], "无序")
            # no spot anywhere -> heatmap unusable, decision still logged
            out = engine.evaluate([alert(event_id="e3", strike=950.0)], CFG, lg, sd, now, quote_fn=Q(12.4, 12.6),
                                  heatmap_fn=lambda tk: {"spot": None, "cells": []}, bars_fn=lambda tk: BARS, spot_fn=lambda tk: None)
            self.assertFalse(out[0]["heatmap"]["ok"])
            self.assertEqual(out[0]["spot"]["reason"], "无现价")

    def test_f1_shadow_capacity_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd, lg = Path(tmp), Ledger(Path(tmp), 25_000)
            now = datetime(2026, 10, 15, 11, 0, tzinfo=ET)
            cfg1 = config._merge(CFG, {"portfolio": {"max_new_per_day": 1}})
            out = engine.evaluate([alert(), alert(event_id="e2", ticker="NVDA", strike=180.0)], cfg1, lg, sd, now,
                                  quote_fn=Q(12.2, 12.3), heatmap_fn=lambda tk: HM, bars_fn=lambda tk: BARS)
            self.assertEqual([o["action"] for o in out], ["OPEN", "REJECT"])
            sh = json.loads((sd / "f1_shadow" / "ledger.json").read_text())
            self.assertEqual([p["ticker"] for p in sh["open"]], ["NVDA"])
            self.assertTrue(sh["open"][0]["f1"]["below_avg"])
            res = f1_shadow.mark(cfg1, sd, now, quote_fn=Q(20.0, 20.2))
            res = f1_shadow.mark(cfg1, sd, now, quote_fn=Q(14.0, 14.2))
            self.assertEqual(res["closed"][0]["reason"], "trailing_stop")
            self.assertIn("Shadow only (OOS)  F1=True (ask < avg)    n   1", f1_shadow.report(sd, "2026-10-01"))


class OfflineDemoTest(unittest.TestCase):
    """Runs the shipped examples/ fixture end to end through run_once with file-based sources."""

    def test_examples_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp) / "state"
            shutil.copytree(ROOT / "examples" / "state", sd, ignore=shutil.ignore_patterns("ledger.json", "events.jsonl",
                            "decisions.jsonl", "alerts.jsonl", "feed_watermark.json", "f1_shadow", "quotes.json"))
            cfg = config.load(sd / "config.json")
            rd = lambda ch, start: feed.read_inbox(ch, start, inbox=sd / "inbox")
            qf = lambda codes: quotes.file_snapshot(codes, sd / "quotes.json")
            hf = lambda tk: heatmap.file_snapshot(tk, sd / "heatmap")
            bf = lambda tk: json.loads((sd / "daily_bars" / f"{tk}.json").read_text())
            sf = lambda tk: quotes.file_spot(tk, sd / "spots.json")
            run = lambda hhmm, q: (shutil.copy(ROOT / "examples" / f"quotes_{q}.json", sd / "quotes.json"),
                                   engine.run_once(cfg, sd, now=datetime.fromisoformat(f"2026-10-15T{hhmm}:00-04:00"), force=True,
                                                   read_fn=rd, quote_fn=qf, heatmap_fn=hf, bars_fn=bf, spot_fn=sf))[1]
            r0 = run("10:50", "t0")
            self.assertIsNone(r0["error"])
            self.assertEqual(r0["new_alerts"], 8)
            self.assertEqual([d["action"] for d in r0["decisions"]].count("OPEN"), 2)
            self.assertEqual(r0["f1_shadow"]["open"], 1)
            by_key = {d["key"]: d for d in r0["decisions"]}
            self.assertEqual(by_key["MU|C|935|2026-10-19"]["heatmap"]["structure"], "跳板")
            self.assertEqual(by_key["AMD|C|240|2026-11-20"]["heatmap"]["structure"], "悬崖")
            self.assertEqual(by_key["TSLA|P|400|2026-10-31"]["stage"], "execution")
            self.assertEqual(by_key["AMD|C|240|2026-11-20"]["spot"], {"value": 236.0, "source": config.SPOT_SOURCE})
            r1 = run("10:55", "t1")
            self.assertEqual((r1["new_alerts"], r1["closed"]), (0, []))
            r2 = run("11:00", "t2")
            self.assertEqual(sorted(c["reason"] for c in r2["closed"]), ["hard_stop", "trailing_stop"])
            self.assertAlmostEqual(r2["cash"], 25_000 - 1260 - 1240 + 940 + 1600)
            self.assertIn("OPEN", brief(r0))
            self.assertIn("WinRate 50%", cmd_report(cfg, sd))


if __name__ == "__main__":
    unittest.main()
