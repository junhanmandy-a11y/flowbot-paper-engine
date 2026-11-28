"""Flowbot CLI (paper trading only; there is no broker order path in this package).

  python3 -m flowbot run-once [--force] [--now ISO]   one ingest -> decide -> mark cycle
  python3 -m flowbot loop [--interval 90]             continuous intraday loop
  python3 -m flowbot report                           equity, positions, win rate, gate attribution
  python3 -m flowbot replay MSGS.json                 offline hard-filter funnel on a message dump
  python3 -m flowbot quote MU C 650 2026-12-18        fetch one live quote through the configured source
  python3 -m flowbot spot MU                          underlying spot through the configured source
  python3 -m flowbot web [--host H] [--port 8787]      local web dashboard
  python3 -m flowbot gex MU [--expiry 2026-12-18]     build / show the dealer GEX heatmap for a ticker
  python3 -m flowbot anchor [--since YYYY-MM-DD]      ANCHOR (trend / exec / permission) cross-tab
  python3 -m flowbot.f1_shadow [--since YYYY-MM-DD]   F1 shadow ledger vs main ledger
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics as st
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, engine, f1_shadow, feed, heatmap, quotes, strategy
from .paper import Ledger


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []


def brief(r: dict) -> str:
    out = [f'{r["now_et"]}  RTH={r["rth"]}  NewAlerts={r["new_alerts"]}  Open={r["open"]}  '
           f'Cash=${r["cash"]:,.0f}  Equity=${r["equity"]:,.0f}']
    if r.get("error"):
        out.append(f'  ERROR {r["error"]}')
    for d in r["decisions"]:
        hm = (d.get("heatmap") or {}).get("label") or "no-heatmap"
        tag = f'{d.get("trend_state") or "-"}/{d["exec_state"]}/{d.get("permission") or "-"}'
        if d["action"] == "OPEN":
            out.append(f'  OPEN  {d["key"]} {d["qty"]}x @ {d["price"]}  (alert AVG {d["avg"]}, ${d["premium"] / 1e3:.0f}K) | {hm} | {tag}')
        elif d["stage"] != "filter":
            out.append(f'  skip  {d["key"]}  [{d["stage"]}] {d["reason"]} | {hm} | {tag}')
    nf = collections.Counter(d["reason"] for d in r["decisions"] if d["stage"] == "filter")
    if nf:
        out.append("  Filtered out: " + ", ".join(f"{k}×{v}" for k, v in nf.most_common()))
    for c in r["closed"]:
        out.append(f'  CLOSE {c["key"]} @ {c["exit"]}  {c["ret"]:+.1%}  ${c["pnl"]:+,.0f}  {c["reason"]}')
    f1 = r.get("f1_shadow") or {}
    if f1.get("open") or f1.get("closed"):
        out.append(f'  F1 shadow: open {f1.get("open", 0)}, closed now {len(f1.get("closed") or [])}')
    return "\n".join(out)


def cmd_report(cfg: dict, sd: Path) -> str:
    lg = Ledger(sd, cfg["portfolio"]["starting_cash"])
    eq, start = lg.equity(), lg.d["starting_cash"]
    out = [f'Equity (last bid) ${eq:,.0f}  Start ${start:,.0f}  ({eq / start - 1:+.1%})  Cash ${lg.d["cash"]:,.0f}']
    for p in lg.open:
        out.append(f'  OPEN {p["key"]} {p["qty"]}x  entry {p["entry"]}  mark {p["last_mark"]}  peak {p["peak"]}  '
                   f'{p["last_mark"] / p["entry"] - 1:+.1%} | {p.get("heatmap") or ""}')
    c = lg.closed
    if c:
        w = [x for x in c if x["ret"] > 0]
        l = [x for x in c if x["ret"] <= 0]
        avg_w = st.mean(x["ret"] for x in w) if w else 0.0
        avg_l = st.mean(x["ret"] for x in l) if l else 0.0
        pf = (sum(x["pnl"] for x in w) / abs(sum(x["pnl"] for x in l))) if l and sum(x["pnl"] for x in l) else float("inf")
        out.append(f'Closed {len(c)}  WinRate {len(w) / len(c):.0%}  PnL ${sum(x["pnl"] for x in c):+,.0f}  '
                   f'AvgWin {avg_w:+.0%}  AvgLoss {avg_l:+.0%}  ProfitFactor {pf:.2f}')
        out.append(f'  Exit reasons: {dict(collections.Counter(x["reason"] for x in c))}')
    d = _jsonl(sd / "decisions.jsonl")
    if d:
        out.append(f'Decisions {len(d)}: {dict(collections.Counter(x["stage"] for x in d))}')
        out.append(f'  Top rejections: {collections.Counter(x["reason"] for x in d if x["action"] == "REJECT").most_common(8)}')
        hm = collections.Counter((x.get("heatmap") or {}).get("structure") or "n/a" for x in d if x["stage"] != "filter")
        if hm:
            out.append(f'  GEX structure (post-filter): {dict(hm)}')
    return "\n".join(out)


def cmd_anchor(sd: Path, since: str) -> str:
    d = [x for x in _jsonl(sd / "decisions.jsonl") if x["ts"][:10] >= since and x.get("exec_state")]
    if not d:
        return "No decisions."
    out = [f"ANCHOR cross-tab since {since} ({len(d)} decisions)"]
    tab = collections.Counter((x.get("trend_state") or "-", x["exec_state"], x.get("permission") or "-") for x in d)
    for (t, e, p), n in sorted(tab.items(), key=lambda kv: -kv[1]):
        out.append(f"  {t:8} {e:11} {p:8} {n:4}")
    al = collections.Counter(("aligned" if x.get("aligned") else "not-aligned") for x in d if x["exec_state"] == "CONFIRMED")
    if al:
        out.append(f"  Filled trades trend alignment: {dict(al)}")
    return "\n".join(out)


def cmd_replay(cfg: dict, msgs_path: str) -> str:
    msgs = json.loads(Path(msgs_path).read_text(encoding="utf-8"))
    alerts = sorted((a for m in msgs for a in feed.parse_message(m)), key=lambda a: a["ts_et"])
    seen, passed, reasons = set(), [], collections.Counter()
    for a in alerts:
        k = feed.contract_key(a)
        if k in seen:
            reasons["同合约重复"] += 1
            continue
        seen.add(k)
        why = strategy.hard_filter(a, cfg["filter"])
        (reasons.update([why]) if why else passed.append(a))
    if not alerts:
        return "No valid alerts found in file."
    out = [f"Alerts {len(alerts)} -> passed hard filter {len(passed)} ({alerts[0]['ts_et'][:10]} -> {alerts[-1]['ts_et'][:10]})",
           f"  Rejections: {reasons.most_common()}"]
    out += [f'  PASS {feed.contract_key(a)}  ${a["premium_usd"] / 1e3:.0f}K AVG {a["avg_price"]} {a["dte"]}DTE  @{a["ts_et"][11:16]}' for a in passed]
    return "\n".join(out)


def cmd_quote(ticker: str, right: str, strike: float, expiry: str) -> str:
    code = quotes.option_code(ticker.upper(), right.upper(), strike, expiry)
    try:
        q = quotes.snapshot([code]).get(code)
    except Exception as e:
        return f"{code}: 无报价 (source={config.QUOTE_SOURCE}) — {type(e).__name__}: {e}"
    if not q:
        return f"{code}: 无报价 (source={config.QUOTE_SOURCE})"
    extra = {k: v for k, v in q.items() if k not in ("bid", "ask", "last") and v is not None}
    sp = quotes.spread_pct(q)
    return (f"{code}  bid {q.get('bid')}  ask {q.get('ask')}  last {q.get('last')}  "
            f"spread {sp:.1%}  source={config.QUOTE_SOURCE}  {extra}") if sp is not None else f"{code}  {q}  source={config.QUOTE_SOURCE}"


def cmd_gex(cfg: dict, sd: Path, ticker: str, expiry: str | None, right: str, strike: float | None, fresh: bool) -> str:
    h = cfg["heatmap"]
    try:
        snap = heatmap.fetch_snapshot(ticker.upper(), sd / "heatmap", 0 if fresh else h["cache_sec"], expiry=expiry, opts=h.get("ibkr"))
    except Exception as e:
        return f"{ticker}: heatmap 不可用 (source={config.HEATMAP_SOURCE}) — {type(e).__name__}: {e}"
    cells = snap.get("cells") or []
    out = [f'{snap.get("ticker", ticker)}  spot {snap.get("spot")}  generated {snap.get("generated_at")}  source={snap.get("source") or config.HEATMAP_SOURCE}'
           f'  cells {len(cells)}  expirations {", ".join(snap.get("expirations") or sorted({c.get("expiration") for c in cells if c.get("expiration")}))}']
    exp = expiry or (max((c.get("expiration") or "") for c in cells) if cells else None)
    agg = heatmap.per_strike(cells, exp)
    spot = snap.get("spot") or 0
    if agg and spot:
        f = heatmap.features(snap, right=right, strike=strike or spot, expiry=exp, window_pct=h["window_pct"], thick_ratio=h["thick_ratio"], spring_pct=h["spring_pct"])
        out.append(f'  {right} @ {strike or spot:g} (expiries <= {exp}): {f.get("label") or f.get("reason")}  score {f.get("score")}  path_ratio {f.get("path_ratio")}')
        rows = sorted(agg.items(), key=lambda kv: -abs(kv[1]))[:12]
        top = max(abs(v) for _, v in rows) or 1
        out.append("  strike        net dealer GEX ($/1%)   side")
        for k, v in sorted(rows):
            bar = "█" * max(1, int(abs(v) / top * 24))
            out.append(f'  {k:>8g}  {v:>+16,.0f}  {"上" if k > spot else "下"}  {bar}')
    return "\n".join(out)


def cmd_spot(ticker: str) -> str:
    try:
        v = quotes.spot(ticker.upper())
    except Exception as e:
        return f"{ticker.upper()}: 现价不可用 (source={config.SPOT_SOURCE}) — {type(e).__name__}: {e}"
    return f"{ticker.upper()}  spot {v}  source={config.SPOT_SOURCE}" if v else f"{ticker.upper()}: 无现价 (source={config.SPOT_SOURCE})"


def _parse_now(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=engine.ET)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="flowbot", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="config.json overriding DEFAULTS (default: STATE/config.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r1 = sub.add_parser("run-once")
    r1.add_argument("--force", action="store_true", help="evaluate even outside RTH")
    r1.add_argument("--now", help="pretend it is this ISO time (ET if no offset) — deterministic replays")
    lp = sub.add_parser("loop")
    lp.add_argument("--interval", type=int, default=90)
    sub.add_parser("report")
    an = sub.add_parser("anchor")
    an.add_argument("--since", default="2000-01-01")
    rp = sub.add_parser("replay")
    rp.add_argument("msgs")
    wp = sub.add_parser("web")
    wp.add_argument("--host", default="127.0.0.1")
    wp.add_argument("--port", type=int, default=8787)
    gp = sub.add_parser("gex")
    gp.add_argument("ticker"); gp.add_argument("--expiry"); gp.add_argument("--right", default="C", choices=["C", "P"])
    gp.add_argument("--strike", type=float); gp.add_argument("--fresh", action="store_true", help="ignore the cache")
    sp = sub.add_parser("spot")
    sp.add_argument("ticker")
    qp = sub.add_parser("quote")
    qp.add_argument("ticker"); qp.add_argument("right", choices=["C", "P", "c", "p"]); qp.add_argument("strike", type=float); qp.add_argument("expiry")
    args = ap.parse_args(argv)
    cfg = config.load(args.config)
    sd = config.STATE_DIR

    if args.cmd == "run-once":
        print(brief(engine.run_once(cfg, sd, now=_parse_now(args.now), force=args.force)))
    elif args.cmd == "report":
        print(cmd_report(cfg, sd))
    elif args.cmd == "anchor":
        print(cmd_anchor(sd, args.since))
    elif args.cmd == "replay":
        print(cmd_replay(cfg, args.msgs))
    elif args.cmd == "quote":
        print(cmd_quote(args.ticker, args.right, args.strike, args.expiry))
    elif args.cmd == "spot":
        print(cmd_spot(args.ticker))
    elif args.cmd == "gex":
        print(cmd_gex(cfg, sd, args.ticker, args.expiry, args.right, args.strike, args.fresh))
    elif args.cmd == "web":
        from . import web
        web.main(cfg, sd, args.host, args.port)
    elif args.cmd == "loop":
        interval = max(60, args.interval)
        while True:
            print(brief(engine.run_once(cfg, sd)), flush=True)
            time.sleep(interval)


if __name__ == "__main__":
    main()
