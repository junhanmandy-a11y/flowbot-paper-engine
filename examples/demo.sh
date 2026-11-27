#!/usr/bin/env bash
# End-to-end offline demo: 3 simulated cycles on 2026-10-15 using file-based sources only.
set -euo pipefail
cd "$(dirname "$0")/.."
export FLOWBOT_STATE="$PWD/examples/state" FLOWBOT_FEED=file FLOWBOT_QUOTES=file FLOWBOT_HEATMAP=file FLOWBOT_BARS=file
rm -rf "$FLOWBOT_STATE"/{ledger.json,events.jsonl,decisions.jsonl,alerts.jsonl,feed_watermark.json,f1_shadow,quotes.json}

echo "══ 10:50 ET  ingest 8 alerts -> 5-layer funnel -> open paper positions"
cp examples/quotes_t0.json "$FLOWBOT_STATE/quotes.json"
python3 -m flowbot run-once --force --now 2026-10-15T10:50:00

echo; echo "══ 10:55 ET  MU bid -24% (1st hard-stop hit, needs 2) / NVDA bid +58% (trailing armed)"
cp examples/quotes_t1.json "$FLOWBOT_STATE/quotes.json"
python3 -m flowbot run-once --force --now 2026-10-15T10:55:00

echo; echo "══ 11:00 ET  MU 2nd confirmation -> hard_stop / NVDA gives back 20pp -> trailing_stop"
cp examples/quotes_t2.json "$FLOWBOT_STATE/quotes.json"
python3 -m flowbot run-once --force --now 2026-10-15T11:00:00

echo; echo "══ report"; python3 -m flowbot report
echo; echo "══ anchor"; python3 -m flowbot anchor
echo; echo "══ F1 shadow"; python3 -m flowbot.f1_shadow --since 2026-10-01
echo; echo "══ replay (hard filter only)"; python3 -m flowbot replay examples/state/inbox/2026-10-15.json
