"""Configuration, runtime paths and pluggable data-source selection.

Every external dependency is selected by an environment variable so the engine can run fully
offline (file-based sources, the default) or against live local gateways:

  FLOWBOT_STATE     state directory (ledger, decisions, caches)      default ~/.local/state/flowbot
  FLOWBOT_FEED      alert source   file | discord-cli                default file  (STATE/inbox/*.json)
  FLOWBOT_QUOTES    quote source   file | ibkr | futu                default file  (STATE/quotes.json)
  FLOWBOT_SPOT      underlying spot file | ibkr | futu               default = FLOWBOT_QUOTES (STATE/spots.json)
  FLOWBOT_HEATMAP   GEX source     file | ibkr | yhs                 default file  (STATE/heatmap/<TICKER>.json)
  FLOWBOT_BARS      daily bars     file | ibkr | yhs                 default file  (STATE/daily_bars/<TICKER>.json)
  IBKR_BASE_URL     Client Portal Gateway REST root                  default https://localhost:5000/v1/api
  IBKR_VERIFY_SSL   verify the gateway's TLS cert (1/0)              default 0 (gateway uses a self-signed cert)
"""
from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path

HOME = Path.home()
STATE_DIR = Path(os.environ.get("FLOWBOT_STATE", HOME / ".local/state/flowbot"))

FEED_SOURCE = os.environ.get("FLOWBOT_FEED", "file")
QUOTE_SOURCE = os.environ.get("FLOWBOT_QUOTES", "file")
SPOT_SOURCE = os.environ.get("FLOWBOT_SPOT", QUOTE_SOURCE)      # underlying spot: file | ibkr | futu (defaults to quotes)
HEATMAP_SOURCE = os.environ.get("FLOWBOT_HEATMAP", "file")
BARS_SOURCE = os.environ.get("FLOWBOT_BARS", "file")

# Optional live backends (only used when the corresponding *_SOURCE is switched away from "file").
IBKR_BASE_URL = os.environ.get("IBKR_BASE_URL", "https://localhost:5000/v1/api")
IBKR_VERIFY_SSL = os.environ.get("IBKR_VERIFY_SSL", "0") not in ("0", "", "false", "no")
GEX_CLIENT_DIR = Path(os.environ.get("GEX_CLIENT_DIR", HOME / "gex-api-client"))
DISCORD_CLI = Path(os.environ.get("DISCORD_CLI", HOME / ".local/bin/discord-cli"))
FUTU_PY = Path(os.environ.get("FUTU_PY", HOME / ".venvs/futu-api/bin/python"))
FUTU_HOST = os.environ.get("FUTU_HOST", "127.0.0.1")
FUTU_PORT = int(os.environ.get("FUTU_PORT", "11111"))

GUILD_ID = os.environ.get("FLOWBOT_GUILD_ID", "YOUR_GUILD_ID")
FLOW_CHANNEL = os.environ.get("FLOWBOT_FLOW_CHANNEL", "YOUR_FLOW_CHANNEL_ID")

# Entry cutoff (ET): after this time alerts are still scored and logged, but no new paper positions are opened.
ENTRY_END = "11:30"

DEFAULTS = {
    # ── 1. Hard alert filter ──
    "filter": {
        "min_avg_price": 2.0,        # contract price >= $2.00
        "min_dte": 2,                # exclude 0-1 DTE
        "max_dte": 120,
        "min_premium_usd": 200_000,  # single alert notional >= $200K
        "session_start": "09:31",
        "session_end": "15:59",
        "max_alert_age_sec": 300,    # never chase alerts older than 5 minutes
        "blacklist": ["SPX", "SPXW", "NDX", "VIX", "XSP"],
    },
    # ── 2. Dealer GEX heatmap ──
    "heatmap": {
        "enabled": True,
        "gate": "off",               # off = record & score only | soft = reject if score < min_score
        "min_score": 0,
        "window_pct": 0.25,
        "spring_pct": 0.025,
        "thick_ratio": 0.40,
        "cache_sec": 600,
        "max_lag_min": 13,           # reject if the snapshot is older than this (live sources only)
        "ibkr": {                    # FLOWBOT_HEATMAP=ibkr: chain window used to compute dealer GEX
            "window_pct": 0.25,      # strikes within ±25% of spot
            "max_strikes": 24,       # nearest N strikes per month (bounds secdef/info calls on a cold cache)
            "max_expiries": 6,       # nearest N expirations
            "horizon_days": 45,      # always cover this far out; extended to the alert's expiry when later
        },
    },
    # ── 3. Execution reality gate ──
    "execution": {
        "max_spread_pct": 0.10,      # (ask - bid) / mid <= 10%
        "max_chase_pct": 0.10,       # live ask <= alert avg * 1.10
        "require_quote": True,       # never fill at alert avg_price
    },
    # ── 4. ANCHOR (trend / execution / permission) ──
    "anchor": {
        "min_room_pct": 0.01,
        "room_wall_ratio": 0.35,
        "window_pct": 0.15,
        "late_minutes": 90,
    },
    # ── Portfolio & sizing ──
    "portfolio": {
        "starting_cash": 25_000,
        "budget_per_trade": 1_500,
        "max_open": 8,
        "max_new_per_day": 5,
        "one_per_ticker_side": True,
        "entry_end": ENTRY_END,
    },
    # ── 5. Exit & risk ──
    "exit": {
        "hard_stop_pct": -0.20,      # -20% hard stop, needs 2 consecutive confirming quotes
        "stop_confirmations": 2,
        "trail_mode": "pp",          # pp = percentage-point giveback | pct = drawdown from peak price
        "trail_activate_pct": 0.50,
        "trail_giveback_pct": 0.20,
        "trail_floor_pct": 0.30,
        "max_hold_days": 14,
        "exit_dte": 1,
        "flat_by": "15:50",          # EOD flatten (ET); None allows overnight holds
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load(path: str | os.PathLike | None = None) -> dict:
    p = Path(path) if path else STATE_DIR / "config.json"
    over = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    return _merge(DEFAULTS, over)
