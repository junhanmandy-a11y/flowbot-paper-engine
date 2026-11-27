"""NYSE trading calendar: full holidays and 13:00 ET early closes (2025-2027)."""
from __future__ import annotations

from datetime import date, datetime, timedelta

HOLIDAYS = {
    # 2025
    "2025-01-01", "2025-01-09", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19",
    "2025-07-04", "2025-09-01", "2025-11-27", "2025-12-25",
    # 2026
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19", "2026-07-03",
    "2026-09-07", "2026-11-26", "2026-12-25",
    # 2027
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
    "2027-09-06", "2027-11-25", "2027-12-24",
}
EARLY_CLOSE = {"2025-07-03", "2025-11-28", "2025-12-24", "2026-11-27", "2026-12-24", "2027-11-26"}


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d.isoformat() not in HOLIDAYS


def close_hhmm(d: date) -> str:
    return "13:00" if d.isoformat() in EARLY_CLOSE else "16:00"


def flat_by(d: date, hhmm: str | None, lead_min: int = 10) -> str | None:
    """EOD flatten time, pulled earlier on half-days (15:50 -> 12:50 on a 13:00 close)."""
    if not hhmm:
        return hhmm
    c = datetime.strptime(close_hhmm(d), "%H:%M") - timedelta(minutes=lead_min)
    return min(hhmm, c.strftime("%H:%M"))


def in_rth(now_et: datetime) -> bool:
    d = now_et.date()
    return is_trading_day(d) and "09:30" <= now_et.strftime("%H:%M") < close_hhmm(d)


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def last_of_week(d: date) -> bool:
    return is_trading_day(d) and next_trading_day(d).isocalendar()[1] != d.isocalendar()[1]
