"""F1 shadow ledger: out-of-sample tracking of alerts that passed every signal and execution gate but were
rejected only by portfolio capacity (max open / daily cap / same ticker+side). Each gets a 1-lot shadow
position marked with the same exit rules, so the factor can be judged on trades the book could not take."""
from __future__ import annotations

import argparse
import json
import statistics as st
from datetime import datetime
from pathlib import Path

from .paper import Ledger

V = "f1-2026-11-18"
CAPACITY = ("持仓已满", "今日开仓数已满", "同标的同方向已有仓")
MAX_OPEN = 60
SHADOW_CASH = 1e9


def tag(px: float | None, avg: float | None) -> dict:
    """F1 = live ask below the alert average (i.e. the follower got a better price than the alert)."""
    if not px or not avg:
        return {"v": V, "ok": False}
    return {"v": V, "ok": True, "ask": px, "avg": avg, "below_avg": px < avg, "gap_pct": round((px / avg - 1) * 100, 2)}


def book(state_dir: Path) -> Ledger:
    return Ledger(state_dir / "f1_shadow", SHADOW_CASH)


def record(rejects: list[tuple[dict, str, float, dict]], state_dir: Path, now_et: datetime) -> list[dict]:
    if not rejects:
        return []
    lg, out = book(state_dir), []
    for a, key, px, row in rejects:
        if lg.has_contract(key) or len(lg.open) >= MAX_OPEN:
            continue
        hm = row.get("heatmap") if (row.get("heatmap") or {}).get("ok") else None
        pos = lg.buy(a, key, px, 1, now_et, hm)
        pos["f1"] = row.get("f1") or tag(px, a.get("avg_price"))
        pos["reject_reason"] = row.get("reason")
        out.append(pos)
    lg.save()
    return out


def mark(cfg: dict, state_dir: Path, now_et: datetime, **kw) -> dict:
    lg = book(state_dir)
    if not lg.open:
        return {"open": 0, "closed": []}
    from . import engine
    closed = engine.mark(cfg, lg, now_et, **kw)
    lg.save()
    return {"open": len(lg.open), "closed": closed}


def _below(p: dict) -> bool | None:
    f = p.get("f1")
    if f and f.get("ok"):
        return f["below_avg"]
    if p.get("entry") and p.get("alert_avg"):
        return p["entry"] < p["alert_avg"]
    return None


def rows(state_dir: Path, since: str) -> list[dict]:
    out = []
    for src, path in (("实际", state_dir / "ledger.json"), ("影子", state_dir / "f1_shadow" / "ledger.json")):
        if not path.exists():
            continue
        for p in json.loads(path.read_text(encoding="utf-8"))["closed"]:
            if p["opened_at"][:10] >= since and _below(p) is not None:
                out.append({"src": src, "below": _below(p), "right": p["right"], "ret": p["ret"], "day": p["opened_at"][:10]})
    return out


def summary(rs: list[dict]) -> dict:
    if not rs:
        return {"n": 0}
    return {"n": len(rs), "days": len({r["day"] for r in rs}), "win": sum(r["ret"] > 0 for r in rs) / len(rs),
            "mean": st.mean(r["ret"] for r in rs)}


def report(state_dir: Path, since: str) -> str:
    rs = rows(state_dir, since)
    lines = [f"F1 Shadow Review ({V}, closed since {since}; F1 = ask < alert avg_price)"]
    for name, sel in (("All", lambda r: True), ("Shadow only (OOS)", lambda r: r["src"] == "影子"),
                      ("Call", lambda r: r["right"] == "C"), ("Put", lambda r: r["right"] == "P")):
        for lab, b in (("F1=True (ask < avg)", True), ("F1=False (ask >= avg)", False)):
            s = summary([r for r in rs if sel(r) and r["below"] is b])
            txt = f"n {s['n']:3}  {s['days']}d  win {s['win']:.0%}  mean {s['mean']:+.1%}" if s["n"] else "n   0"
            lines.append(f"  {name:18} {lab:22} {txt}")
    return "\n".join(lines)


def main(argv=None):
    from . import config
    ap = argparse.ArgumentParser(prog="flowbot.f1_shadow")
    ap.add_argument("--since", default="2026-11-18")
    a = ap.parse_args(argv)
    print(report(config.STATE_DIR, a.since))


if __name__ == "__main__":
    main()
