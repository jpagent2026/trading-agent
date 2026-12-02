"""HK regime log row (Rook's /workspace/.rook-private/hk-regime/log.csv).

Mechanical columns are computed here: qqq_pct and spy_pct (session close vs prior close, Alpaca SIP,
adjustment=all, the same bars the Turtle book uses; matches the box rows to 2 decimals), HK's
activity for the session read from HK Connection's own ledger, HK account equity, and the two
Turtle books' equity. The judgment columns (Mark's regime label and his 1-month top/bottom
sectors) come from the box sync; when the box hasn't sent them they are left blank.
HK text columns are written as plain counts ("3 opened"), not Rook's hand-written summaries.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
HEADER = ["date", "regime", "top_sectors_1mo", "bottom_sectors_1mo", "qqq_pct", "spy_pct", "hk_opened", "hk_closed",
          "hk_realized_usd", "hk_realized_R", "hk_equity", "turtle_equity", "turtle_btc_equity"]


def pct_change(series: list[dict], today: str) -> Optional[float]:
    """Close-to-close % change for `today` from a sorted [{d, Close}] series."""
    ds = [r["d"] for r in series]
    if today not in ds:
        return None
    i = ds.index(today)
    if i == 0:
        return None
    return round((series[i]["Close"] / series[i - 1]["Close"] - 1) * 100, 2)


def _et_date(ts: Optional[str]) -> Optional[str]:
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts)[:10]
    if t.tzinfo is None:
        return t.date().isoformat()
    return t.astimezone(ET).date().isoformat()


def hk_activity(trades: list[dict], today: str) -> dict:
    """Counts from HK Connection's trades table rows (read-only). opened = entries filled on `today`
    (ET); closed = exits on `today`; realized = sum of realized_pnl of trades closed on `today`."""
    opened = [t for t in trades if t.get("status") in ("open", "closed") and _et_date(t.get("entry_time")) == today]
    closed = [t for t in trades if t.get("status") == "closed" and _et_date(t.get("exit_time")) == today]
    realized = round(sum(float(t.get("realized_pnl") or 0) for t in closed), 2)
    return {"opened": len(opened), "closed": len(closed), "realized_usd": realized,
            "opened_symbols": sorted({t["symbol"] for t in opened}), "closed_symbols": sorted({t["symbol"] for t in closed})}


def build_row(today: str, qqq_pct: Optional[float], spy_pct: Optional[float], hk: Optional[dict],
              turtle_equity: Optional[float], turtle_btc_equity: Optional[float], mark: Optional[dict]) -> dict:
    mark = mark or {}

    def num(x: Any) -> str:
        return "" if x is None else f"{x:.2f}"
    act = (hk or {}).get("activity")
    return {
        "date": today,
        "regime": mark.get("regime", ""),
        "top_sectors_1mo": mark.get("top_sectors_1mo", ""),
        "bottom_sectors_1mo": mark.get("bottom_sectors_1mo", ""),
        "qqq_pct": num(qqq_pct), "spy_pct": num(spy_pct),
        "hk_opened": "n/a" if act is None else str(act["opened"]),
        "hk_closed": "n/a" if act is None else str(act["closed"]),
        "hk_realized_usd": "n/a" if act is None else f"{act['realized_usd']:.2f}",
        "hk_realized_R": "n/a",
        "hk_equity": "n/a" if (hk or {}).get("equity") is None else f"{hk['equity']:.2f}",
        "turtle_equity": num(turtle_equity), "turtle_btc_equity": num(turtle_btc_equity),
    }


def append_row(csv_text: str, row: dict) -> str:
    """Append one row, or replace that date's row. Other lines are kept byte for byte (Rook's
    hand-written rows keep their own quoting)."""
    lines = [ln for ln in csv_text.split("\n") if ln != ""] if csv_text.strip() else []
    if not lines or next(csv.reader([lines[0]]), []) != HEADER:
        lines.insert(0, ",".join(HEADER))
    kept = [lines[0]] + [ln for ln in lines[1:] if ln.strip() and next(csv.reader([ln]), [""])[0] != row["date"]]
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow([row[k] for k in HEADER])
    return "\n".join(kept) + "\n" + buf.getvalue()
