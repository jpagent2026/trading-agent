"""Fixture builders for the ledger-job tests: ledgers, bars and a fake Alpaca (no network)."""
from __future__ import annotations

import copy
import datetime as dt
import json
import math
from pathlib import Path

from cron.ledgers.challenge import BOTS
from cron.ledgers.turtle_book import BOOKS as TURTLE_BOOKS

TODAY, PREV = "2026-12-01", "2026-11-30"


def b(d, o, h, l, c):
    return {"t": f"{d}T05:00:00Z", "o": o, "h": h, "l": l, "c": c, "v": 1000, "n": 10, "vw": c}


def challenge_bars() -> dict:
    """Alpaca-shaped bars for PREV and TODAY (what fetch.py saves as data/challenge.json)."""
    rows = {
        "SPY": ((730.0, 735.0, 728.0, 732.9), (733.0, 740.0, 731.0, 739.1)),
        "AAA": ((50.0, 51.0, 49.0, 50.0), (50.5, 52.0, 50.1, 51.5)),      # pending BUY fills at 50.5
        "BBB": ((20.0, 20.5, 19.5, 20.0), (19.8, 20.0, 17.0, 17.5)),      # intraday stop 18 touched
        "CCC": ((100.0, 101.0, 99.0, 100.0), (99.0, 99.5, 94.0, 95.0)),   # close-stop 96 breached
        "DDD": ((10.0, 10.2, 9.9, 10.0), (9.5, 9.8, 9.4, 9.7)),           # pending exit sold at open 9.5
        "EEE": ((30.0, 31.0, 29.0, 30.0), (36.0, 38.5, 35.5, 37.0)),      # +20% rule -> breakeven, target touch, big move
        "DECK": ((83.0, 84.0, 82.0, 83.5), (83.2, 84.0, 82.5, 83.0)),     # standing cond not met
        "FFF": ((40.0, 41.0, 39.0, 40.0), (41.0, 42.0, 40.5, 41.5)),      # fills, stop reset (expected 40)
        "GGG": ((5.0, 5.1, 4.9, 5.0), (5.0, 5.1, 4.9, 5.05)),             # order received after the open: waits
        "ZZZ": ((7.0, 7.1, 6.9, 7.0), (7.0, 7.1, 6.9, 7.0)),              # SELL of an unheld name: rejected
    }
    return {s: [b(PREV, *r[0]), b(TODAY, *r[1])] for s, r in rows.items()}


def _empty_book():
    return {"ledger": {"cash": 2000, "positions": [], "closed": [], "spy_start": None},
            "orders": {"pending": [], "filled": [], "rejected": []}, "equity_csv": "date,equity,cash,open_count,spy_pct_since_start\n"}


def challenge_books() -> dict:
    books = {bot: _empty_book() for bot in BOTS}
    dan = books["dan"]
    dan["ledger"] = {"cash": 1000.0, "spy_start": 749.66, "closed": [], "positions": [
        {"ticker": "BBB", "shares": 10.0, "entry_price": 20.0, "entry_date": "2026-11-20", "cost": 200.0, "stop": 18.0,
         "stop_type": "intraday", "target": None, "note": None, "rules": None, "last_close": 20.0},
        {"ticker": "CCC", "shares": 2.0, "entry_price": 100.0, "entry_date": "2026-11-20", "cost": 200.0, "stop": 96.0,
         "stop_type": "close", "target": 120.0, "note": None, "rules": None, "last_close": 100.0},
        {"ticker": "DDD", "shares": 20.0, "entry_price": 11.0, "entry_date": "2026-11-18", "cost": 220.0, "stop": 10.2,
         "stop_type": "close", "target": None, "note": None, "rules": None, "last_close": 10.0,
         "pending_exit": "Close 10.0 < close-stop 10.2 on 2026-11-30; sell at next session open"},
        {"ticker": "EEE", "shares": 5.0, "entry_price": 30.0, "entry_date": "2026-11-19", "cost": 150.0, "stop": 26.4,
         "stop_type": "close", "target": 38.0, "note": None, "rules": ["Move stop to breakeven at +20%, then trail 20% below the highest close"],
         "last_close": 30.0},
    ]}
    dan["orders"]["pending"] = [
        {"side": "BUY", "ticker": "AAA", "dollars": 200, "received": "2026-11-30T20:00-05:00", "stop": 44.0, "stop_type": "close"},
        {"side": "BUY", "ticker": "GGG", "dollars": 100, "received": "2026-12-01T10:15-05:00", "stop": 4.4},
        {"side": "SELL", "ticker": "ZZZ", "received": "2026-11-30T20:00-05:00"},
        {"side": "BUY", "ticker": "AAA", "dollars": 5000, "received": "2026-11-30T21:00-05:00", "stop": 44.0},
    ]
    books["buffett"]["orders"]["pending"] = [
        {"side": "BUY", "ticker": "DECK", "dollars": 200, "reason": "Add on pullback", "received": "2026-11-13T16:37-05:00",
         "condition": "STANDING: fill at the open on any session where DECK opens at or below $78; stays pending"}]
    books["growth"]["orders"]["pending"] = [
        {"side": "BUY", "ticker": "FFF", "dollars": 150, "received": "2026-11-29T19:00-05:00", "stop": 34.0, "expected_entry": 40.0,
         "stop_type": "close", "target": 60.0}]
    return books


# ------------------------------------------------------------------ Turtle fixtures
def weekdays(start: str, end: str) -> list[str]:
    d, e, out = dt.date.fromisoformat(start), dt.date.fromisoformat(end), []
    while d <= e:
        if d.weekday() < 5 and d.isoformat() != "2026-11-26":
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def alldays(start: str, end: str) -> list[str]:
    d, e, out = dt.date.fromisoformat(start), dt.date.fromisoformat(end), []
    while d <= e:
        out.append(d.isoformat()); d += dt.timedelta(days=1)
    return out


def _walk(days, base, amp, seed, last=None):
    out = []
    for i, d in enumerate(days):
        c = base * (1 + 0.04 * math.sin(i / 9.0 + seed) + 0.015 * math.sin(i * 1.7 + seed * 3))
        o = c * (1 + 0.003 * math.sin(i * 2.3 + seed)); h = max(o, c) * (1 + amp); l = min(o, c) * (1 - amp)
        out.append([d, round(o, 4), round(h, 4), round(l, 4), round(c, 4)])
    if last:
        out[-1] = [days[-1]] + last(out)
    return [b(*r) for r in out]


def turtle_bars() -> tuple[dict, list]:
    days = weekdays("2025-01-02", TODAY)
    def qqq_break(rows):   # today's high clears the prior 20-day high
        hi = max(r[2] for r in rows[-21:-1]); return [hi * 0.999, hi * 1.02, hi * 0.995, hi * 1.01]
    def gld_drop(rows):    # today's low breaks the 10-day low (trail exit)
        lo = min(r[3] for r in rows[-11:-1]); return [lo * 1.01, lo * 1.015, lo * 0.97, lo * 0.98]
    etf = {"SPY": _walk(days, 700, 0.006, 0.1), "QQQ": _walk(days, 600, 0.008, 1.3, qqq_break),
           "GLD": _walk(days, 380, 0.005, 2.2, gld_drop), "SLV": _walk(days, 45, 0.01, 3.1)}
    btc = _walk(alldays("2025-01-01", TODAY), 90000, 0.02, 4.4)
    return etf, btc


def turtle_books(etf: dict) -> dict:
    gld = etf["GLD"]
    entry = gld[-6]["c"]
    pos = {"ticker": "GLD", "shares": 1.5, "entry": entry, "fixed": entry * 0.9, "entry_date": gld[-6]["t"][:10],
           "raw_level": entry, "atr": 4.0}
    out = {}
    for name in TURTLE_BOOKS:
        out[name] = {"ledger": {"name": name, "starting_cash": 2000, "cash": 2000 - 1.5 * entry, "high_water_mark": 2000,
                                "universe": TURTLE_BOOKS[name], "start_date": "2026-11-16", "positions": [copy.deepcopy(pos)],
                                "closed": [], "spy_start": 749.66},
                     "trades": [], "equity_csv": "date,equity,cash,open_count,spy_pct_since_start\n"}
    return out


def write_box(root: Path, books: dict, tbooks: dict, regime_csv: str = "") -> None:
    for name, bk in {**books, **tbooks}.items():
        d = root / name; d.mkdir(parents=True, exist_ok=True)
        (d / "ledger.json").write_text(json.dumps(bk["ledger"], indent=1))
        if "orders" in bk:
            (d / "orders.json").write_text(json.dumps(bk["orders"], indent=1))
        if "trades" in bk:
            (d / "trades.json").write_text(json.dumps(bk["trades"], indent=1))
        (d / "equity.csv").write_text(bk["equity_csv"])


class FakeMD:
    """Stands in for cron.ledgers.market.MarketData: no network, records calls."""
    def __init__(self, trading=True, ch=None, etf=None, btc=None, holidays=()):
        self.trading = trading; self.holidays = set(holidays)
        self.ch = ch if ch is not None else challenge_bars()
        e, bt = turtle_bars()
        self.etf = etf if etf is not None else e
        self.btc = btc if btc is not None else bt
        self.calls = []

    def is_trading_day(self, day):
        self.calls.append(("calendar", day))
        return self.trading and day not in self.holidays and dt.date.fromisoformat(day).weekday() < 5

    def prev_trading_day(self, day):
        d = dt.date.fromisoformat(day) - dt.timedelta(days=1)
        while d.weekday() >= 5 or d.isoformat() in self.holidays | {"2026-11-26"}:
            d -= dt.timedelta(days=1)
        return d.isoformat()

    def stock_bars(self, symbols, start, adjustment):
        self.calls.append(("stock_bars", tuple(symbols), start, adjustment))
        src = self.ch if adjustment == "split" else self.etf
        return {s: [x for x in src.get(s, []) if x["t"][:10] >= start] for s in symbols if s in src}

    def btc_bars(self, start):
        self.calls.append(("btc_bars", start)); return list(self.btc)


def seed_payload(as_of=PREV, books=None, tbooks=None, regime_csv=None) -> dict:
    etf, _ = turtle_bars()
    bk = books or challenge_books(); tb = tbooks or turtle_books(etf)
    allb = {k: {kk: vv for kk, vv in v.items()} for k, v in {**bk, **tb}.items()}
    return {"kind": "seed", "as_of": as_of, "books": allb,
            "regime_log_csv": regime_csv if regime_csv is not None else
            "date,regime,top_sectors_1mo,bottom_sectors_1mo,qqq_pct,spy_pct,hk_opened,hk_closed,hk_realized_usd,hk_realized_R,hk_equity,turtle_equity,turtle_btc_equity\n"}
