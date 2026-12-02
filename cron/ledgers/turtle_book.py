"""Turtle and Turtle + BTC system books: one session.

Port of the box script /workspace/bot-challenge/run_turtle_MMDD.py (2026-12-01 version) and the
indicator prep in /workspace/turtle-backtest/turtle.py, in plain Python (no pandas on the server).
prep() reproduces pandas' rolling max/min, shift and Wilder ewm(alpha=1/20, adjust=False,
min_periods=20) step for step, so the levels match the box to the last bit (see the tests).

BTC handling (one deliberate difference from the box, flagged in the PR): at ~4:30 PM ET the
current UTC BTC bar is still partial, so BTC bars are processed for every COMPLETE UTC day after
the last one processed, up to yesterday. The box script only ever listed today (or the weekend
dates on Mondays) while truncating BTC data at yesterday, so weekday BTC bars were never checked.
"""
from __future__ import annotations

import copy
import datetime as dt
from typing import Any, Optional

SLIP = 0.0005          # turtle.py SLIP
RISK = 0.02            # T.__dict__.get("RISK", 0.02) in the box script: turtle.py has no RISK, so 0.02
MIN_POS_PCT = 0.05
N_ENTRY, N_EXIT, N_ATR, N_MOM = 20, 10, 20, 126
BOOKS = {"turtle": ["SPY", "QQQ", "GLD", "SLV"], "turtle-btc": ["SPY", "QQQ", "GLD", "SLV", "BTC-USD"]}
ETFS = ["SPY", "QQQ", "GLD", "SLV"]


def bars_to_series(raw_bars: list[dict]) -> list[dict]:
    """Alpaca bars [{t,o,h,l,c}] -> sorted [{d, Open, High, Low, Close}] (one per date, first wins)."""
    seen, out = set(), []
    for b in sorted(raw_bars, key=lambda x: x["t"]):
        d = b["t"][:10]
        if d in seen:
            continue
        seen.add(d)
        out.append({"d": d, "Open": float(b["o"]), "High": float(b["h"]), "Low": float(b["l"]), "Close": float(b["c"])})
    return out


def prep(series: list[dict], n_entry: int = N_ENTRY, n_exit: int = N_EXIT, n_atr: int = N_ATR) -> list[dict]:
    """turtle.prep(): entry_lvl = prior n_entry-bar high, trail = prior n_exit-bar low,
    atr = Wilder ATR(n_atr) as of the prior bar, mom = prior bar's 126-bar momentum. None = NaN."""
    n = len(series)
    H = [r["High"] for r in series]; L = [r["Low"] for r in series]; C = [r["Close"] for r in series]
    tr = []
    for i in range(n):
        if i == 0:
            tr.append(H[0] - L[0])
        else:
            tr.append(max(H[i] - L[i], abs(H[i] - C[i - 1]), abs(L[i] - C[i - 1])))
    # pandas ewm(alpha, adjust=False, min_periods) mean, same operation order as pandas' Cython loop
    # pandas turns alpha into a centre of mass and back: com = (1-a)/a, alpha = 1/(1+com), which is
    # 0.05000000000000001 rather than 0.05. Reproduce it so ATR matches the box bit for bit.
    a0 = 1.0 / n_atr
    com = (1.0 - a0) / a0
    alpha = 1.0 / (1.0 + com)
    old_wt_factor = 1.0 - alpha
    new_wt = alpha
    atr: list[Optional[float]] = []
    weighted = None
    for i, cur in enumerate(tr):
        if i == 0:
            weighted = cur; old_wt = 1.0
        else:
            old_wt *= old_wt_factor
            if weighted != cur:
                weighted = old_wt * weighted + new_wt * cur
                weighted /= (old_wt + new_wt)
            old_wt = 1.0
        atr.append(weighted if i + 1 >= n_atr else None)
    out = []
    for i in range(n):
        r = dict(series[i])
        r["entry_lvl"] = max(H[i - n_entry:i]) if i >= n_entry else None
        r["trail"] = min(L[i - n_exit:i]) if i >= n_exit else None
        r["atr"] = atr[i - 1] if i >= 1 else None
        r["mom"] = (C[i - 1] / C[i - 1 - N_MOM] - 1) if i - 1 - N_MOM >= 0 else None
        out.append(r)
    return out


def _by_date(rows: list[dict]) -> dict:
    return {r["d"]: r for r in rows}


def run_book(ledger: dict, trades: Any, data: dict, tickers: list[str], days: list[str],
             spy_start_date: str, today: str, btc_full_last_close: Optional[float] = None) -> dict:
    """One run of the box's run(). data = {ticker: prepped rows (truncated for processing)}.
    Returns {"ledger", "trades", "equity_row", "log", "equity"}. Inputs are not modified."""
    L = copy.deepcopy(ledger)
    tr = copy.deepcopy(trades) if isinstance(trades, list) else []
    idx = {t: _by_date(data[t]) for t in tickers}
    spy = idx["SPY"]
    spyopen = float(spy[spy_start_date]["Open"])
    spyclose = float(spy[today]["Close"])
    cash, hwm = L["cash"], L["high_water_mark"]
    pos = {p["ticker"]: p for p in L["positions"]}
    last: dict[str, float] = {}
    log: list[str] = []
    for day in days:
        bars = {t: idx[t][day] for t in tickers if day in idx[t]}
        exited = set()
        for t in list(pos):
            if t not in bars:
                continue
            b, p = bars[t], pos[t]
            stop = max(p["fixed"], b["trail"])
            px = b["Open"] if b["Open"] <= stop else (stop if b["Low"] <= stop else None)
            if px is not None:
                f = px * (1 - SLIP); cash += p["shares"] * f
                tr.append(dict(ticker=t, entry_date=p["entry_date"], entry=p["entry"], exit_date=day, exit=f, shares=p["shares"],
                               fixed=p["fixed"], pnl=p["shares"] * (f - p["entry"]),
                               reason="gap" if b["Open"] <= stop else ("fixed" if stop == p["fixed"] else "trail")))
                del pos[t]; exited.add(t); log.append(f"{day} EXIT {t} @ {f:.2f}")
        cands = []
        for t, b in bars.items():
            if t in pos or t in exited or b["entry_lvl"] is None or b["atr"] is None or b["atr"] <= 0:
                continue
            if b["High"] >= b["entry_lvl"]:
                cands.append((-(b["mom"] if b["mom"] is not None else -9), t))
        cands.sort()
        for _, t in cands:
            b = bars[t]; raw = max(b["Open"], b["entry_lvl"]); fill = raw * (1 + SLIP); fixed = raw - 2 * b["atr"]
            sh = min(RISK * hwm / (fill - fixed), cash / fill)
            eqn = cash + sum(q["shares"] * last.get(u, q["entry"]) for u, q in pos.items())
            if sh <= 0 or sh * fill < MIN_POS_PCT * eqn:
                log.append(f"{day} SKIP {t}"); continue
            cash -= sh * fill
            pos[t] = dict(ticker=t, shares=sh, entry=fill, fixed=fixed, entry_date=day, raw_level=raw, atr=b["atr"])
            log.append(f"{day} ENTRY {t} {sh:.4f} @ {fill:.2f} fixed {fixed:.2f} atr {b['atr']:.2f} lvl {b['entry_lvl']:.2f}")
            stop = max(fixed, b["trail"])
            if b["Low"] <= stop:
                f2 = stop * (1 - SLIP); cash += sh * f2
                tr.append(dict(ticker=t, entry_date=day, entry=fill, exit_date=day, exit=f2, shares=sh, fixed=fixed,
                               pnl=sh * (f2 - fill), reason="same-bar"))
                del pos[t]; log.append(f"{day} SAME-BAR STOP {t}")
        for t, b in bars.items():
            last[t] = b["Close"]
        # box: last[t] (KeyError if a held ticker had no bar that day); fall back to its last mark
        eq = cash + sum(p["shares"] * last.get(t, p.get("last", p["entry"])) for t, p in pos.items()); hwm = max(hwm, eq)
    mark = {t: float(data[t][-1]["Close"]) for t in tickers}
    if "BTC-USD" in mark and btc_full_last_close is not None:
        mark["BTC-USD"] = float(btc_full_last_close)
    eq = cash + sum(p["shares"] * mark[t] for t, p in pos.items())
    hwm = max(hwm, eq)
    for t, p in pos.items():
        p["last"] = mark[t]; p["next_active_stop"] = float(max(p["fixed"], data[t][-1]["Low"]))  # box placeholder
    L.update(cash=cash, high_water_mark=hwm, positions=list(pos.values()), spy_start=spyopen)
    spp = round((spyclose / spyopen - 1) * 100, 2)
    row = f"{today},{eq:.2f},{cash:.2f},{len(pos)},{spp}"
    return {"ledger": L, "trades": tr, "equity_row": row, "log": log, "equity": round(eq, 2)}


def btc_days_to_process(btc_rows: list[dict], through: Optional[str], today: str) -> list[str]:
    """Complete UTC BTC days after `through`, up to the day before `today`."""
    yday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    return [r["d"] for r in btc_rows if (through is None or r["d"] > through) and r["d"] <= yday]


def run_session(books: dict, etf_raw: dict, btc_raw: list[dict], today: str, btc_through: Optional[str]) -> dict:
    """Both Turtle books for session `today`. books = {"turtle": {"ledger","trades"}, "turtle-btc": {...}}.
    etf_raw = {sym: alpaca bars (adjustment=all)}, btc_raw = alpaca crypto bars for BTC/USD."""
    data = {}
    for s in ETFS:
        rows = prep(bars_to_series(etf_raw.get(s, [])))
        data[s] = [r for r in rows if r["d"] <= today]
        if not data[s] or data[s][-1]["d"] != today:
            raise ValueError(f"no {s} bar for {today}")
    btc_full = prep(bars_to_series(btc_raw)) if btc_raw else []
    yday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    btc_trunc = [r for r in btc_full if r["d"] <= yday]
    out = {}
    for name, tick in BOOKS.items():
        st = books[name]
        d = {t: data[t] for t in tick if t in data}
        days = [today]
        full_last = None
        if "BTC-USD" in tick:
            if not btc_trunc:
                raise ValueError("no BTC bars")
            d["BTC-USD"] = btc_trunc
            days = sorted(set(btc_days_to_process(btc_trunc, btc_through, today)) | {today})
            full_last = btc_full[-1]["Close"]
        res = run_book(st["ledger"], st.get("trades"), d, tick, days, st["ledger"].get("start_date", "2026-11-16"), today, full_last)
        res["days"] = days
        out[name] = res
    out["btc_through"] = btc_trunc[-1]["d"] if btc_trunc else btc_through
    return out

