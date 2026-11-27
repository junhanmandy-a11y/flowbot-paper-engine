"""Paper ledger (paper only: there is no broker, order or account API anywhere in this package).
State: ledger.json (atomic replace) + events.jsonl (OPEN/CLOSE lifecycle)."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path


class Ledger:
    def __init__(self, state_dir: Path, starting_cash: float):
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = state_dir / "ledger.json"
        if self.path.exists():
            self.d = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.d = {"starting_cash": starting_cash, "cash": starting_cash, "open": [], "closed": []}

    @property
    def open(self) -> list[dict]:
        return self.d["open"]

    @property
    def closed(self) -> list[dict]:
        return self.d["closed"]

    def has(self, ticker: str, right: str) -> bool:
        return any(p["ticker"] == ticker and p["right"] == right for p in self.open)

    def has_contract(self, key: str) -> bool:
        return any(p["key"] == key for p in self.open + self.closed)

    def opened_on(self, day: str) -> int:
        return sum(p["opened_at"][:10] == day for p in self.open + self.closed)

    def equity(self, marks: dict[str, float] | None = None) -> float:
        marks = marks or {}
        return self.d["cash"] + sum(marks.get(p["key"], p.get("last_mark", p["entry"])) * p["qty"] * 100 for p in self.open)

    def buy(self, alert: dict, key: str, price: float, qty: int, now: datetime, hm: dict | None) -> dict:
        pos = {"key": key, "ticker": alert["ticker"], "right": alert["right"], "strike": alert["strike"],
               "expiry": alert["expiry"], "qty": qty, "entry": price, "peak": price, "last_mark": price,
               "opened_at": now.isoformat(), "alert_event": alert["event_id"], "alert_avg": alert["avg_price"],
               "alert_premium": alert["premium_usd"], "heatmap": (hm or {}).get("label"),
               "heatmap_score": (hm or {}).get("score"), "stop_hits": 0}
        self.d["cash"] -= price * qty * 100
        self.open.append(pos)
        self._event("OPEN", pos)
        return pos

    def sell(self, pos: dict, price: float, reason: str, now: datetime) -> dict:
        self.open.remove(pos)
        self.d["cash"] += price * pos["qty"] * 100
        done = {**pos, "exit": price, "closed_at": now.isoformat(), "reason": reason,
                "ret": price / pos["entry"] - 1, "pnl": (price - pos["entry"]) * pos["qty"] * 100}
        self.closed.append(done)
        self._event("CLOSE", done)
        return done

    def _event(self, kind: str, row: dict):
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, **row}, ensure_ascii=False) + "\n")

    def save(self):
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
