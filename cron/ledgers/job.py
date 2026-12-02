"""The daily run plus the two box syncs (seed once, then pending orders / Mark's label daily)."""
from __future__ import annotations

import datetime as dt
import logging
import time
import traceback
from typing import Any, Callable, Optional

from . import challenge, regime_log, turtle_book
from .market import MarketData
from .store import REGIME, Store

log = logging.getLogger("cron.ledgers")

TURTLE_HISTORY_START = "2025-01-01"   # same as the box's fetch.py
HkSnapshot = Callable[[], Optional[dict]]   # -> {"equity": float|None, "trades": [rows]} or None


class SyncError(ValueError):
    pass


# ---------------------------------------------------------------- syncs from the box
def seed(store: Store, payload: dict) -> dict:
    """Load the box's books once. Refused if already seeded unless payload["replace"] is true."""
    if store.seeded() and not payload.get("replace"):
        raise SyncError("already seeded; send replace=true to overwrite the dry-run copy")
    books = payload.get("books") or {}
    need = set(challenge.BOTS) | set(turtle_book.BOOKS)
    missing = sorted(need - set(books))
    if missing:
        raise SyncError(f"seed is missing books: {', '.join(missing)}")
    as_of = str(payload.get("as_of") or "")
    try:
        dt.date.fromisoformat(as_of)
    except ValueError:
        raise SyncError("seed needs as_of = the last session already in the box files (YYYY-MM-DD)")
    for b in challenge.BOTS:
        bk = books[b]
        if not isinstance(bk.get("ledger"), dict) or not isinstance(bk.get("orders"), dict):
            raise SyncError(f"{b}: ledger and orders must be JSON objects")
        for k in ("pending", "filled"):
            bk["orders"].setdefault(k, [])
    if store.state.exists():
        import shutil
        shutil.rmtree(store.state)
    for b in challenge.BOTS:
        bk = books[b]
        store.write_json(f"{b}/ledger.json", bk["ledger"])
        store.write_json(f"{b}/orders.json", bk["orders"])
        store.write_text(f"{b}/equity.csv", bk.get("equity_csv", ""))
    for b in turtle_book.BOOKS:
        bk = books[b]
        store.write_json(f"{b}/ledger.json", bk["ledger"])
        store.write_json(f"{b}/trades.json", bk.get("trades") or [])
        store.write_text(f"{b}/equity.csv", bk.get("equity_csv", ""))
    store.write_text(f"{REGIME}/log.csv", payload.get("regime_log_csv") or ",".join(regime_log.HEADER) + "\n")
    btc_through = payload.get("btc_through") or (dt.date.fromisoformat(as_of) - dt.timedelta(days=1)).isoformat()
    m = store.set_meta(seeded_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), seed_as_of=as_of,
                       last_done=as_of, btc_through=btc_through, dry_run=True)
    return {"ok": True, "seeded": True, "as_of": as_of, "btc_through": m["btc_through"]}


def _okey(od: dict) -> tuple:
    return (str(od.get("side")), str(od.get("ticker")), str(od.get("received")), str(od.get("dollars")))


def merge_pending(store: Store, payload: dict) -> dict:
    """Add the box's new pending orders. Additive and idempotent: an order already pending, filled
    or rejected in the dry-run copy (same side, ticker, received time and dollars) is ignored, so the
    box can send its whole pending list every day, before or after its own run."""
    if not store.seeded():
        raise SyncError("not seeded yet: send a seed first")
    added: dict[str, list[str]] = {}
    for b, body in (payload.get("books") or {}).items():
        if b not in challenge.BOTS:
            raise SyncError(f"unknown book {b!r}")
        pend = body.get("pending") if isinstance(body, dict) else None
        if not isinstance(pend, list):
            raise SyncError(f"{b}: pending must be a list")
        o = store.read_json(f"{b}/orders.json")
        seen = {_okey(x) for k in ("pending", "filled", "rejected") for x in o.get(k, [])}
        for od in pend:
            if not isinstance(od, dict) or not od.get("ticker") or od.get("side") not in ("BUY", "SELL"):
                raise SyncError(f"{b}: each order needs side BUY/SELL and a ticker")
            if od.get("side") == "BUY" and not od.get("condition") and not (od.get("received") and od.get("dollars")):
                raise SyncError(f"{b}: BUY {od.get('ticker')} needs received and dollars")
            if _okey(od) not in seen:
                o["pending"].append(od); seen.add(_okey(od)); added.setdefault(b, []).append(od["ticker"])
        store.write_json(f"{b}/orders.json", o)
    mark = payload.get("mark")
    if mark:
        day = str(mark.get("date") or "")
        dt.date.fromisoformat(day)
        store.write_json(f"{REGIME}/mark-{day}.json", {k: str(mark.get(k) or "") for k in
                                                       ("date", "regime", "top_sectors_1mo", "bottom_sectors_1mo")})
    return {"ok": True, "added": added, "mark_saved": bool(mark)}


# ---------------------------------------------------------------- the daily run
def run_for_date(store: Store, md: MarketData, day: str, hk_snapshot: Optional[HkSnapshot] = None,
                 force: bool = False, now: Callable[[], float] = time.time) -> dict:
    t0 = now()
    if not md.is_trading_day(day):
        return {"ok": True, "skipped": f"{day} is not a trading day (Alpaca calendar)"}
    if not store.seeded():
        return {"ok": False, "error": "not seeded yet"}
    meta = store.meta()
    if meta.get("last_done") and day <= meta["last_done"] and not force:
        return {"ok": True, "skipped": f"{day} already done (last_done {meta['last_done']})"}
    if day < meta.get("seed_as_of", ""):
        return {"ok": False, "error": f"{day} is before the seed ({meta.get('seed_as_of')})"}
    if day == meta.get("seed_as_of"):
        return {"ok": False, "error": f"{day} is the seed day; the box already ran it"}
    if store.has_snapshot(day):
        store.restore(day)            # rerun from the pre-run state, so a rerun never double-counts
    else:
        store.snapshot(day)
    meta = store.meta()
    try:
        prev = md.prev_trading_day(day)
        # ---- challenge books (split-adjusted SIP, like fetch.py's challenge.json)
        books = store.challenge_books()
        raw = md.stock_bars(challenge.symbols_needed(books), start=prev, adjustment="split")
        bars = challenge.index_bars(raw)
        ch_out = {}
        for b in challenge.BOTS:
            r = challenge.run_book(b, books[b]["orders"], books[b]["ledger"], bars, day, prev)
            ch_out[b] = r
        # ---- Turtle books (adjustment=all, history from 2025-01-01, like fetch.py)
        etf_raw = md.stock_bars(turtle_book.ETFS, start=TURTLE_HISTORY_START, adjustment="all")
        etf_raw = {s: [x for x in v if x["t"][:10] <= day] for s, v in etf_raw.items()}
        btc_raw = [x for x in md.btc_bars(TURTLE_HISTORY_START) if x["t"][:10] <= day]
        tb = turtle_book.run_session(store.turtle_books(), etf_raw, btc_raw, day, meta.get("btc_through"))
        # ---- HK regime log row
        series = {s: turtle_book.bars_to_series(etf_raw.get(s, [])) for s in ("QQQ", "SPY")}
        hk = None
        if hk_snapshot is not None:
            try:
                snap = hk_snapshot()
                if snap is not None:
                    hk = {"equity": snap.get("equity"),
                          "activity": regime_log.hk_activity(snap.get("trades") or [], day) if snap.get("trades") is not None else None}
            except Exception as e:  # HK figures are optional; the row says n/a
                log.warning("hk snapshot failed: %s", e)
        row = regime_log.build_row(day, regime_log.pct_change(series["QQQ"], day), regime_log.pct_change(series["SPY"], day),
                                   hk, tb["turtle"]["equity"], tb["turtle-btc"]["equity"], store.mark_for(day))
        # ---- write (only after everything computed)
        for b, r in ch_out.items():
            store.write_json(f"{b}/orders.json", r["orders"]); store.write_json(f"{b}/ledger.json", r["ledger"])
            store.append_equity(b, r["equity_row"])
        for b in turtle_book.BOOKS:
            r = tb[b]
            store.write_json(f"{b}/ledger.json", r["ledger"]); store.write_json(f"{b}/trades.json", r["trades"])
            store.append_equity(b, r["equity_row"])
        store.write_text(f"{REGIME}/log.csv", regime_log.append_row(store.read_text(f"{REGIME}/log.csv"), row))
        store.set_meta(last_done=day, btc_through=tb["btc_through"], last_run_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        summary = {
            "dry_run": True, "date": day, "prev": prev,
            "challenge": {b: {"equity_row": r["equity_row"], "notes": r["notes"], **r["summary"]} for b, r in ch_out.items()},
            "turtle": {b: {"equity_row": tb[b]["equity_row"], "log": tb[b]["log"], "days": tb[b]["days"]} for b in turtle_book.BOOKS},
            "regime_row": row, "hk_activity": (hk or {}).get("activity"),
            "runtime_s": round(now() - t0, 2),
        }
        store.write_run(day, "summary.json", summary)
        (store.root / "runs" / day / "error.json").unlink(missing_ok=True)
        store.prune_snapshots()
        return {"ok": True, "date": day, "summary": summary}
    except Exception as e:
        store.restore(day)
        err = {"dry_run": True, "date": day, "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()[-2000:]}
        store.write_run(day, "error.json", err)
        log.error("ledger run %s failed: %s", day, err["error"])
        return {"ok": False, "date": day, "error": err["error"]}
