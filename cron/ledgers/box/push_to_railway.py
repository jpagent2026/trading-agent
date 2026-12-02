"""Box -> HK Connection sync for the DRY-RUN ledger job. Reads the box files; never edits them.

  # once, after the user has set LEDGERS_* on Railway and the job shows "seeded": false
  python -m cron.ledgers.box.push_to_railway seed            [--as-of 2026-12-02]
  # every weekday ~4:15 PM ET, before the 4:30 PM run (safe to repeat; duplicates are ignored)
  python -m cron.ledgers.box.push_to_railway pending         [--date 2026-12-03]
  # print the payload instead of sending it
  python -m cron.ledgers.box.push_to_railway pending --print

Needs LEDGERS_TOKEN in the environment (never on the command line). LEDGERS_URL defaults to
HK Connection's public URL. This only POSTs to /ledgers/sync, which only writes the job's own files.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

from . import payloads

DEFAULT_URL = "https://hk-connection-production.up.railway.app"


def post(url: str, token: str, body: dict) -> dict:
    req = urllib.request.Request(url.rstrip("/") + "/ledgers/sync", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", choices=["seed", "pending"])
    ap.add_argument("--as-of", help="seed: last session already in the box files (default: dan/equity.csv's last row)")
    ap.add_argument("--replace", action="store_true", help="seed: overwrite an existing dry-run copy")
    ap.add_argument("--date", help="pending: session date for Mark's label (default: today ET)")
    ap.add_argument("--print", action="store_true", help="print the payload, don't send")
    a = ap.parse_args(argv)
    if a.kind == "seed":
        body = payloads.seed_payload(as_of=a.as_of, replace=a.replace)
    else:
        day = a.date or dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        body = payloads.pending_payload(day)
    if a.print:
        print(json.dumps(body, indent=1)); return 0
    res = post(os.getenv("LEDGERS_URL", DEFAULT_URL), payloads.env_token(), body)
    print(json.dumps(res, indent=1))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
