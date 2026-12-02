"""When the daily run is due. All decisions are made in America/New_York, so daylight saving needs
no special handling inside HK Connection. For a standalone Railway cron (UTC schedules), see
cron_window_ok(): schedule it at both 20:30 and 21:30 UTC and the wrong one skips itself."""
from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LATEST = time(23, 30)          # catch-up limit if the process restarted late
CRON_WINDOW = (time(16, 20), time(17, 20))


def et_now(now_utc: Optional[datetime] = None) -> datetime:
    n = now_utc or datetime.now(timezone.utc)
    if n.tzinfo is None:
        n = n.replace(tzinfo=timezone.utc)
    return n.astimezone(ET)


def due(now_utc: datetime, last_done: Optional[str], run_at: tuple[int, int] = (16, 30)) -> Optional[str]:
    """ET session date to run now, or None. Weekend days never; holidays are checked by the caller
    against Alpaca's calendar (we don't hardcode them)."""
    n = et_now(now_utc)
    day = n.date().isoformat()
    if n.weekday() >= 5 or last_done == day:
        return None
    if time(*run_at) <= n.time() <= LATEST:
        return day
    return None


def cron_window_ok(now_utc: datetime) -> bool:
    """Standalone cron: `30 20,21 * * 1-5` (UTC). In winter (EST) 21:30 UTC = 4:30 PM ET runs and
    20:30 UTC = 3:30 PM ET skips; in summer (EDT) 20:30 UTC = 4:30 PM ET runs and 21:30 UTC =
    5:30 PM ET skips."""
    t = et_now(now_utc).time()
    return CRON_WINDOW[0] <= t < CRON_WINDOW[1]
