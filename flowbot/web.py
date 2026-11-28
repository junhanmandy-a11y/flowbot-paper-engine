"""Local web dashboard (stdlib http.server): read-only view of the paper account plus a button to run one cycle.

  python3 -m flowbot web [--host 127.0.0.1] [--port 8787]

  GET  /                    single-page dashboard (flowbot/static/index.html)
  GET  /api/state           everything the page needs, built from the state directory
  GET  /api/decisions?limit=N&stage=S&q=TEXT
  POST /api/run-once[?force=1]   run one ingest -> decide -> mark cycle (paper only) and return the brief
"""
from __future__ import annotations

import collections
import json
import statistics as st
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, anchor, config, engine, f1_shadow, market_days
from .paper import Ledger

STATIC = Path(__file__).parent / "static"
_RUN_LOCK = threading.Lock()


def _jsonl(p: Path, limit: int | None = None) -> list[dict]:
    if not p.exists():
        return []
    lines = [l for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    if limit:
        lines = lines[-limit:]
    return [json.loads(l) for l in lines]


def _stats(closed: list[dict]) -> dict:
    if not closed:
        return {"n": 0, "win_rate": None, "pnl": 0.0, "avg_win": None, "avg_loss": None, "profit_factor": None,
                "exit_reasons": {}}
    w = [x for x in closed if x["ret"] > 0]
    l = [x for x in closed if x["ret"] <= 0]
    gross_l = abs(sum(x["pnl"] for x in l))
    return {"n": len(closed), "win_rate": len(w) / len(closed), "pnl": sum(x["pnl"] for x in closed),
            "avg_win": st.mean(x["ret"] for x in w) if w else None, "avg_loss": st.mean(x["ret"] for x in l) if l else None,
            "profit_factor": (sum(x["pnl"] for x in w) / gross_l) if gross_l else None,
            "exit_reasons": dict(collections.Counter(x["reason"] for x in closed))}


def equity_curve(ledger: Ledger) -> list[dict]:
    """Realised equity after each close (cash + no open marks), starting from starting_cash."""
    pts = [{"t": None, "equity": ledger.d["starting_cash"], "label": "start"}]
    eq = ledger.d["starting_cash"]
    for c in sorted(ledger.closed, key=lambda x: x["closed_at"]):
        eq += c["pnl"]
        pts.append({"t": c["closed_at"], "equity": round(eq, 2), "label": f'{c["key"]} {c["reason"]} {c["ret"]:+.1%}'})
    if ledger.open:
        pts.append({"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), "equity": round(ledger.equity(), 2),
                    "label": "open positions at last mark"})
    return pts


def decision_row(d: dict) -> dict:
    hm = d.get("heatmap") or {}
    return {"ts": d.get("ts"), "alert_ts": d.get("alert_ts"), "key": d.get("key"), "ticker": d.get("ticker"),
            "right": d.get("right"), "premium": d.get("premium"), "avg": d.get("avg"), "dte": d.get("dte"),
            "stage": d.get("stage"), "action": d.get("action"), "reason": d.get("reason"),
            "price": d.get("price"), "qty": d.get("qty"),
            "heatmap": hm.get("label") if hm.get("ok") else (hm.get("reason") if hm else None),
            "heatmap_score": hm.get("score") if hm.get("ok") else None,
            "spot": (d.get("spot") or {}).get("value"), "spot_source": (d.get("spot") or {}).get("source"),
            "trend_state": d.get("trend_state"), "exec_state": d.get("exec_state"), "permission": d.get("permission"),
            "aligned": d.get("aligned"), "f1": (d.get("f1") or {}).get("below_avg"),
            "quote": d.get("quote") if isinstance(d.get("quote"), dict) else None}


def build_state(cfg: dict, state_dir: Path, decisions_limit: int = 200) -> dict:
    lg = Ledger(state_dir, cfg["portfolio"]["starting_cash"])
    decisions = _jsonl(state_dir / "decisions.jsonl")
    wm_path = state_dir / "feed_watermark.json"
    wm = json.loads(wm_path.read_text()) if wm_path.exists() else {}
    now_et = datetime.now(timezone.utc).astimezone(engine.ET)
    stages = collections.Counter(d["stage"] for d in decisions)
    funnel = [{"stage": "alerts", "label": "告警总数", "n": len(decisions)},
              {"stage": "filter", "label": "通过硬筛选", "n": len(decisions) - stages.get("filter", 0)},
              {"stage": "heatmap", "label": "通过 GEX 闸门", "n": len(decisions) - stages.get("filter", 0) - stages.get("heatmap", 0)},
              {"stage": "execution", "label": "通过执行闸门", "n": stages.get("portfolio", 0) + stages.get("filled", 0)},
              {"stage": "filled", "label": "实际开仓", "n": stages.get("filled", 0)}]
    rejected = collections.Counter(anchor.gate_name(d["reason"]) for d in decisions if d["action"] == "REJECT")
    xtab = collections.Counter((d.get("trend_state") or "-", d.get("exec_state") or "-", d.get("permission") or "-")
                               for d in decisions if d.get("exec_state"))
    structures = collections.Counter(((d.get("heatmap") or {}).get("structure") or "n/a") for d in decisions if d["stage"] != "filter")
    f1_rows = f1_shadow.rows(state_dir, "2000-01-01")
    f1 = {}
    for name, sel in (("all", lambda r: True), ("shadow", lambda r: r["src"] == "影子"),
                      ("call", lambda r: r["right"] == "C"), ("put", lambda r: r["right"] == "P")):
        f1[name] = {"true": f1_shadow.summary([r for r in f1_rows if sel(r) and r["below"] is True]),
                    "false": f1_shadow.summary([r for r in f1_rows if sel(r) and r["below"] is False])}
    shadow = f1_shadow.book(state_dir) if (state_dir / "f1_shadow" / "ledger.json").exists() else None
    eq = lg.equity()
    return {
        "version": __version__, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "now_et": now_et.isoformat(timespec="seconds"), "rth": market_days.in_rth(now_et),
        "trading_day": market_days.is_trading_day(now_et.date()), "close_hhmm": market_days.close_hhmm(now_et.date()),
        "state_dir": str(state_dir),
        "sources": {"feed": config.FEED_SOURCE, "quotes": config.QUOTE_SOURCE, "spot": config.SPOT_SOURCE, "heatmap": config.HEATMAP_SOURCE, "bars": config.BARS_SOURCE},
        "last_run_utc": wm.get("last_run_utc"), "last_alert_utc": wm.get("last_ts_utc"),
        "summary": {"starting_cash": lg.d["starting_cash"], "cash": round(lg.d["cash"], 2), "equity": round(eq, 2),
                    "ret": eq / lg.d["starting_cash"] - 1, "open": len(lg.open), **_stats(lg.closed)},
        "positions": [{**p, "ret": p["last_mark"] / p["entry"] - 1, "value": p["last_mark"] * p["qty"] * 100} for p in lg.open],
        "closed": sorted(lg.closed, key=lambda x: x["closed_at"], reverse=True),
        "equity_curve": equity_curve(lg),
        "funnel": funnel, "rejections": rejected.most_common(),
        "structures": dict(structures),
        "anchor": [{"trend": t, "exec": e, "permission": p, "n": n} for (t, e, p), n in sorted(xtab.items(), key=lambda kv: -kv[1])],
        "f1": f1,
        "shadow": {"open": len(shadow.open), "closed": len(shadow.closed), **_stats(shadow.closed)} if shadow else None,
        "decisions": [decision_row(d) for d in reversed(decisions[-decisions_limit:])],
        "config": {"filter": cfg["filter"], "execution": cfg["execution"], "heatmap": {k: cfg["heatmap"][k] for k in ("gate", "min_score", "window_pct", "thick_ratio")},
                   "portfolio": cfg["portfolio"], "exit": cfg["exit"]},
    }


def filter_decisions(cfg: dict, state_dir: Path, limit: int = 200, stage: str | None = None, q: str | None = None) -> list[dict]:
    rows = [decision_row(d) for d in reversed(_jsonl(state_dir / "decisions.jsonl"))]
    if stage:
        rows = [r for r in rows if r["stage"] == stage]
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in json.dumps(r, ensure_ascii=False).lower()]
    return rows[:limit]


def run_once(cfg: dict, state_dir: Path, force: bool = False) -> dict:
    from .__main__ import brief
    with _RUN_LOCK:
        res = engine.run_once(cfg, state_dir, force=force)
    return {"ok": not res.get("error"), "brief": brief(res), "result": res}


def make_handler(cfg: dict, state_dir: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"flowbot/{__version__}"

        def log_message(self, fmt, *args):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self):
            u = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif u.path == "/api/state":
                    self._json(build_state(cfg, state_dir, int(qs.get("limit", 200))))
                elif u.path == "/api/decisions":
                    self._json(filter_decisions(cfg, state_dir, int(qs.get("limit", 200)), qs.get("stage") or None, qs.get("q") or None))
                elif u.path == "/api/health":
                    self._json({"ok": True, "version": __version__})
                else:
                    self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except Exception as e:  # never take the dashboard down
                self._json({"error": f"{type(e).__name__}: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self):
            u = urlparse(self.path)
            qs = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/api/run-once":
                    self._json(run_once(cfg, state_dir, force=qs.get("force") in ("1", "true")))
                else:
                    self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            except Exception as e:
                self._json({"error": f"{type(e).__name__}: {e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def serve(cfg: dict, state_dir: Path, host: str = "127.0.0.1", port: int = 8787) -> ThreadingHTTPServer:
    state_dir.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((host, port), make_handler(cfg, state_dir))
    return srv


def main(cfg: dict, state_dir: Path, host: str, port: int):
    srv = serve(cfg, state_dir, host, port)
    print(f"flowbot dashboard  http://{host}:{srv.server_port}/   state={state_dir}  "
          f"sources feed={config.FEED_SOURCE} quotes={config.QUOTE_SOURCE} spot={config.SPOT_SOURCE} heatmap={config.HEATMAP_SOURCE} bars={config.BARS_SOURCE}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
