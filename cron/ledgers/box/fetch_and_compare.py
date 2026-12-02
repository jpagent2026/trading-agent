"""Download the DRY-RUN ledger output and compare it with the box files for one session.

  python -m cron.ledgers.box.fetch_and_compare                 # last session the job ran
  python -m cron.ledgers.box.fetch_and_compare --date 2026-12-03
  python -m cron.ledgers.box.fetch_and_compare --local /tmp/ledgers-test --date 2026-12-03

Read-only GETs (/ledgers/files and /ledgers/output, with LEDGERS_TOKEN from the environment).
Writes the downloaded copy and a report under /workspace/ledgers-dryrun/<date>/ and never touches
/workspace/bot-challenge or the regime log. Exit code 0 = everything matched, 1 = differences.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

from .. import compare
from ..store import Store
from . import payloads
from .push_to_railway import DEFAULT_URL

OUT = Path("/workspace/ledgers-dryrun")


def get(url: str, token: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--local", help="compare a local data dir (python -m cron.ledgers.run) instead of Railway")
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args(argv)
    if a.local:
        b = Store(Path(a.local)).bundle()
        summary = None
    else:
        base, tok = os.getenv("LEDGERS_URL", DEFAULT_URL).rstrip("/"), payloads.env_token()
        b = get(base + "/ledgers/files", tok)
        day = a.date or b["meta"].get("last_done")
        summary = get(base + f"/ledgers/output?date={day}", tok)
    day = a.date or b["meta"].get("last_done")
    res = compare.compare(payloads.read_box_state(), b["files"], day)
    out = Path(a.out) / day
    for rel, text in b["files"].items():
        p = out / "dry-run-files" / rel
        p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
    if summary is not None:
        (out / "summary.json").write_text(json.dumps(summary, indent=1))
    (out / "compare.json").write_text(json.dumps(res, indent=1))
    (out / "compare.md").write_text(compare.to_markdown(res))
    print(compare.to_markdown(res)); print(f"written to {out}")
    return 0 if res["match"] else 1


if __name__ == "__main__":
    sys.exit(main())
