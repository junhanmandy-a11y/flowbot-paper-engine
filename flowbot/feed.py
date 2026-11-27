"""Unusual options flow alert ingestion.

Parses the standard 2-line alert format, e.g.
    ARM 277.5 C 2026-10-02
    $331K AVG$11.88 14DTE
from Discord-style message dicts ({"id", "timestamp", "content", "embeds": [{"description"}]}).

Readers (selected by FLOWBOT_FEED):
  file         STATE/inbox/*.json  — each file is one message or a list of messages (offline / replay)
  discord-cli  external `discord-cli messages <channel> --after <iso>` returning JSON
"""
from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config

ET = ZoneInfo("America/New_York")
LINE1 = re.compile(r"^\s*([A-Z][A-Z.]{0,5})\s+([\d.]+)\s+([CP])\s+(\d{4}-\d{2}-\d{2})", re.M)
LINE2 = re.compile(r"\$([\d.]+)\s*([KMB]?)\s+AVG\s*\$([\d.]+)\s+(\d+)\s*DTE", re.I)
MULT = {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}
LOOKBACK_MIN = 60


def _ts(raw) -> datetime:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw, tz=timezone.utc)
    ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def parse_message(m: dict) -> list[dict]:
    texts = [m.get("content") or ""] + [e.get("description") or "" for e in m.get("embeds") or []]
    out = []
    for i, text in enumerate(t for t in texts if t.strip()):
        a, b = LINE1.search(text), LINE2.search(text)
        if not (a and b):
            continue
        ts = _ts(m["timestamp"])
        out.append({
            "event_id": f'{m["id"]}:{i}',
            "message_id": str(m["id"]),
            "ts_utc": ts.astimezone(timezone.utc).isoformat(),
            "ts_et": ts.astimezone(ET).isoformat(),
            "ticker": a.group(1), "right": a.group(3), "strike": float(a.group(2)), "expiry": a.group(4),
            "premium_usd": float(b.group(1)) * MULT[b.group(2).upper()],
            "avg_price": float(b.group(3)),
            "dte": int(b.group(4)),
        })
    return out


def contract_key(a: dict) -> str:
    return f'{a["ticker"]}|{a["right"]}|{a["strike"]:g}|{a["expiry"]}'


# ── readers ───────────────────────────────────────────────────────────────────────────────────────

def read_inbox(channel: str, start: datetime, inbox: Path | None = None) -> list[dict]:
    """Offline reader: every *.json under STATE/inbox (a message dict or a list of them)."""
    inbox = inbox or config.STATE_DIR / "inbox"
    if not inbox.exists():
        return []
    msgs = []
    for p in sorted(inbox.glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for m in data if isinstance(data, list) else [data]:
            if isinstance(m, dict) and "id" in m and "timestamp" in m and _ts(m["timestamp"]) >= start:
                msgs.append(m)
    return msgs


def read_discord_cli(channel: str, start: datetime) -> list[dict]:
    if not config.DISCORD_CLI.exists():
        raise RuntimeError(f"discord-cli not found at {config.DISCORD_CLI}")
    cmd = [str(config.DISCORD_CLI), "messages", channel, "--after", start.astimezone(timezone.utc).isoformat(), "--json"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"discord-cli failed: {res.stderr[:200]}")
    data = json.loads(res.stdout or "[]")
    return data if isinstance(data, list) else data.get("messages", [])


READERS = {"file": read_inbox, "discord-cli": read_discord_cli}


def default_reader():
    return READERS.get(config.FEED_SOURCE, read_inbox)


def ingest(state_dir: Path, *, now: datetime | None = None, max_hours: float = 24.0, read=None) -> list[dict]:
    """Incrementally ingest new alerts (watermark + recent-id dedupe) and append them to alerts.jsonl."""
    now = now or datetime.now(timezone.utc)
    read = read or default_reader()
    wm_path = state_dir / "feed_watermark.json"
    wm = json.loads(wm_path.read_text()) if wm_path.exists() else {}
    last = datetime.fromisoformat(wm["last_ts_utc"]) if wm.get("last_ts_utc") else None
    start = now - timedelta(hours=max_hours) if last is None else min(last, now - timedelta(minutes=LOOKBACK_MIN))
    msgs = read(config.FLOW_CHANNEL, start)
    seen = set(wm.get("recent_ids", []))
    new = []
    for m in sorted(msgs, key=lambda x: _ts(x["timestamp"])):
        for a in parse_message(m):
            if a["event_id"] not in seen:
                new.append(a)
                seen.add(a["event_id"])
    if new:
        with (state_dir / "alerts.jsonl").open("a", encoding="utf-8") as f:
            for a in new:
                f.write(json.dumps(a, ensure_ascii=False) + "\n")
    latest = max([a["ts_utc"] for a in new] + ([wm["last_ts_utc"]] if wm.get("last_ts_utc") else []), default=None)
    wm_path.write_text(json.dumps({"last_ts_utc": latest, "recent_ids": sorted(seen)[-3000:],
                                   "last_run_utc": now.isoformat(), "read": len(msgs)}))
    return new
