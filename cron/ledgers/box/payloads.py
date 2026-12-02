"""Build the sync payloads from the box files (stdlib only; runs on the box, read-only)."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional

from ..challenge import BOTS
from ..turtle_book import BOOKS as TURTLE_BOOKS

BOX = Path("/workspace/bot-challenge")
REGIME_LOG = Path("/workspace/.rook-private/hk-regime/log.csv")
BAROMETER = Path("/workspace/research-feeds/barometer")

def _read(p: Path) -> str:
    with open(p, newline="") as f:          # keep \r\n etc. exactly as on disk
        return f.read()



def _json(p: Path, default=None):
    if not p.exists() or p.stat().st_size == 0:
        return default
    return json.loads(p.read_text())


def _text(p: Path) -> str:
    return _read(p) if p.exists() else ""


def last_equity_date(box: Path = BOX) -> str:
    rows = [r for r in _text(box / "dan" / "equity.csv").splitlines() if r.strip()]
    return rows[-1].split(",")[0]


def seed_payload(box: Path = BOX, regime_log: Path = REGIME_LOG, as_of: Optional[str] = None,
                 replace: bool = False) -> dict:
    books = {}
    for b in BOTS:
        books[b] = {"ledger": _json(box / b / "ledger.json"), "orders": _json(box / b / "orders.json"),
                    "equity_csv": _text(box / b / "equity.csv")}
    for b in TURTLE_BOOKS:
        tr = _json(box / b / "trades.json", [])
        books[b] = {"ledger": _json(box / b / "ledger.json"), "trades": tr if isinstance(tr, list) else [],
                    "equity_csv": _text(box / b / "equity.csv")}
    return {"kind": "seed", "as_of": as_of or last_equity_date(box), "replace": replace, "books": books,
            "regime_log_csv": _text(regime_log)}


def mark_for(day: str, barometer: Path = BAROMETER) -> Optional[dict]:
    """Mark's regime label (from his barometer file's 'Market regime: **...**' line) and the 1-month
    top/bottom three sectors (rank_1m in his sectors_<day>.json), as Rook copies them into the log."""
    md = _text(barometer / f"{day}.md")
    m = re.search(r"Market regime:\s*\*\*(.+?)\*\*", md)
    sec = _json(barometer / "data" / f"sectors_{day}.json", {}) or {}
    rows = sorted(sec.get("rows", []), key=lambda r: r.get("rank_1m", 99))
    if not m and not rows:
        return None
    return {"date": day, "regime": m.group(1).strip().rstrip(".") if m else "",
            "top_sectors_1mo": "|".join(r["ticker"] for r in rows[:3]),
            "bottom_sectors_1mo": "|".join(r["ticker"] for r in rows[::-1][:3])}


def pending_payload(day: str, box: Path = BOX, barometer: Path = BAROMETER) -> dict:
    books = {}
    for b in BOTS:
        o = _json(box / b / "orders.json", {}) or {}
        books[b] = {"pending": o.get("pending", [])}
    return {"kind": "pending", "books": books, "mark": mark_for(day, barometer)}


def read_box_state(box: Path = BOX, regime_log: Path = REGIME_LOG) -> dict:
    """The box files, in the same {relative path: text} shape as GET /ledgers/files."""
    files = {}
    for b in list(BOTS) + list(TURTLE_BOOKS):
        for name in ("ledger.json", "orders.json", "trades.json", "equity.csv"):
            p = box / b / name
            if p.exists():
                files[f"{b}/{name}"] = _read(p)
    if regime_log.exists():
        files["hk-regime/log.csv"] = _read(regime_log)
    return files


def env_token() -> str:
    t = os.getenv("LEDGERS_TOKEN", "").strip()
    if not t:
        raise SystemExit("LEDGERS_TOKEN is not set in this shell (it is never passed on the command line)")
    return t
