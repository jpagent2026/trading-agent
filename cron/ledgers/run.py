"""Command line for the ledger job (box-side test runs, backfills, or a standalone Railway cron).

  python -m cron.ledgers.run seed-from-box --data-dir /tmp/ledgers-test [--as-of 2026-12-01]
  python -m cron.ledgers.run pending-from-box --data-dir /tmp/ledgers-test [--date 2026-12-02]
  python -m cron.ledgers.run run --data-dir /tmp/ledgers-test --date 2026-12-02 [--force]
  python -m cron.ledgers.run cron --data-dir /data/ledgers      # standalone cron (not the recommended setup)

Keys: LEDGERS_ALPACA_KEY_ID / LEDGERS_ALPACA_SECRET_KEY, or on the box RESEARCH_ALPACA_KEY_ID /
RESEARCH_ALPACA_SECRET_KEY. Market-data and calendar GETs only; keys are never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import job, schedule
from .market import MarketData
from .store import Store


def _md() -> MarketData:
    k = os.getenv("LEDGERS_ALPACA_KEY_ID") or os.getenv("RESEARCH_ALPACA_KEY_ID") or ""
    s = os.getenv("LEDGERS_ALPACA_SECRET_KEY") or os.getenv("RESEARCH_ALPACA_SECRET_KEY") or ""
    if not (k and s):
        raise SystemExit("set LEDGERS_ALPACA_KEY_ID / LEDGERS_ALPACA_SECRET_KEY (or RESEARCH_ALPACA_*)")
    return MarketData(k, s)


def _hk_from_url(url: str):
    import urllib.request

    def snap():
        st = json.load(urllib.request.urlopen(url.rstrip("/") + "/status", timeout=30))
        tr = json.load(urllib.request.urlopen(url.rstrip("/") + "/trades?limit=500", timeout=30))
        return {"equity": (st.get("account") or {}).get("equity"), "trades": tr.get("trades")}
    return snap


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["seed-from-box", "pending-from-box", "run", "cron"])
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--date"); ap.add_argument("--as-of"); ap.add_argument("--force", action="store_true")
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--hk-url", help="read HK figures with GET /status and /trades (e.g. HK's public URL)")
    a = ap.parse_args(argv)
    store = Store(Path(a.data_dir))
    if a.cmd == "seed-from-box":
        from .box import payloads
        r = job.seed(store, payloads.seed_payload(as_of=a.as_of, replace=a.replace or not store.seeded()))
    elif a.cmd == "pending-from-box":
        from .box import payloads
        day = a.date or schedule.et_now().date().isoformat()
        r = job.merge_pending(store, payloads.pending_payload(day))
    elif a.cmd == "run":
        if not a.date:
            raise SystemExit("--date is required")
        r = job.run_for_date(store, _md(), a.date, _hk_from_url(a.hk_url) if a.hk_url else None, force=a.force)
    else:
        now = datetime.now(timezone.utc)
        if not schedule.cron_window_ok(now):
            print(json.dumps({"ok": True, "skipped": f"outside the 4:20-5:20 PM ET window ({schedule.et_now(now):%H:%M} ET)"}))
            return 0
        r = job.run_for_date(store, _md(), schedule.et_now(now).date().isoformat(),
                             _hk_from_url(a.hk_url) if a.hk_url else None)
    print(json.dumps(r, indent=1, default=str))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
