"""$2,000 bot-challenge books: one session's fills, stops and marks.

A line-by-line port of the box script Rook runs each weekday after the close
(/workspace/bot-challenge/run_ch_MMDD.py, the 2026-12-01 version), with the hardcoded dates made
parameters. Same order of steps, same arithmetic, same rounding, same file formats, so the output
can be diffed against the box files. Pure functions: no I/O, no network, no orders.

Differences from the box script (all only where the box script would crash or needs a person):
  * a missing daily bar no longer crashes the run: the order waits, or the position keeps its last
    mark, and a "NO BAR" note is written;
  * a conditional ("STANDING: ...") order is never auto-filled (same as the box); the box's
    DECK-specific "WOULD FILL (unexpected)" check is generalised to any "opens at or below $X" text.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any, Optional

BOTS = "buffett dan dispatch mark bio rainey duck theme growth".split()
START_EQUITY = 2000


def index_bars(raw: dict) -> dict:
    """Alpaca /v2/stocks/bars 'bars' payload ({sym: [{t,o,h,l,c,...}]}) -> {sym: {YYYY-MM-DD: bar}}.
    Same lookup as the box's bar(s, d): first bar whose t[:10] == d."""
    out: dict[str, dict[str, dict]] = {}
    for s, bars in (raw or {}).items():
        m = out.setdefault(s, {})
        for b in bars:
            m.setdefault(b["t"][:10], b)
    return out


def symbols_needed(books: dict) -> list[str]:
    """Every ticker the session step can touch (positions + pending orders), plus SPY."""
    syms = {"SPY"}
    for st in books.values():
        syms |= {p["ticker"] for p in st["ledger"].get("positions", [])}
        syms |= {o["ticker"] for o in st["orders"].get("pending", [])}
    return sorted(syms)


_COND_PX = re.compile(r"opens at or below \$?([0-9]+(?:\.[0-9]+)?)", re.I)


def run_book(bot: str, orders: dict, ledger: dict, bars: dict, today: str, prev: str) -> dict:
    """One session for one book. Inputs are not modified. Returns
    {"orders", "ledger", "equity_row", "notes", "summary"}; equity_row has no trailing newline."""
    o = copy.deepcopy(orders)
    L = copy.deepcopy(ledger)
    notes: list[str] = []

    def bar(s: str, d: str) -> Optional[dict]:
        return (bars.get(s) or {}).get(d)

    spy = bar("SPY", today)
    if spy is None:
        raise ValueError(f"no SPY bar for {today}")
    new = []
    # 1) pending exits from prior close-stop breach: sell at today's open
    for p in list(L["positions"]):
        t = p["ticker"]; b = bar(t, today)
        if p.get("pending_exit"):
            if b is None:
                notes.append(f"NO BAR {t} {today}: pending exit waits"); continue
            fp = b["o"]; pnl = (fp - p["entry_price"]) * p["shares"]; L["cash"] = round(L["cash"] + fp * p["shares"], 2)
            L["closed"].append({"ticker": t, "shares": p["shares"], "entry_price": p["entry_price"], "entry_date": p["entry_date"],
                                "exit_price": fp, "exit_date": today, "reason": "close-stop breach, sold next open", "pnl": round(pnl, 2)})
            o["filled"].append({"side": "SELL", "ticker": t, "shares": p["shares"], "fill_price": fp, "fill_date": today,
                                "reason": "close-stop breach sold at open"})
            L["positions"].remove(p); notes.append(f"CLOSE-STOP SELL {t} {p['shares']} @ {fp} pnl {pnl:.2f} cash {L['cash']}")
    # 2) pending orders
    for od in o["pending"]:
        t = od["ticker"]; b = bar(t, today)
        if od.get("condition"):
            m = _COND_PX.search(str(od["condition"]))
            if b is not None and m and b["o"] <= float(m.group(1)) and od.get("dollars", 0) <= L["cash"]:
                notes.append("WOULD FILL (unexpected)")
            notes.append(f"{t} standing cond not met (open {b['o'] if b else None} > {m.group(1) if m else '?'})")
            new.append(od); continue
        if od["side"] == "SELL":
            held = [p for p in L["positions"] if p["ticker"] == t]
            if not held:
                od["rejected"] = "sell of unheld name"; o.setdefault("rejected", []).append(od); notes.append(f"REJECT SELL {t} unheld"); continue
            notes.append("UNHANDLED SELL " + json.dumps(od)); new.append(od); continue
        rec = od["received"]
        if rec[:10] < today or (rec[:10] == today and rec[11:16] < "09:30"):
            if b is None:
                notes.append(f"NO BAR {t} {today}: order waits"); new.append(od); continue
            px = b["o"]; d = od["dollars"]
            if d > L["cash"] + 1e-9:
                od["rejected"] = "buy larger than cash"; o.setdefault("rejected", []).append(od); notes.append(f"REJECT {t} ${d} > cash {L['cash']}"); continue
            sh = round(d / px, 4); cost = sh * px; L["cash"] -= cost
            mult = 0.85 if bot == "growth" else 0.88
            stop = od.get("stop"); exp = od.get("expected_entry")
            if exp is not None and abs(px - exp) > 1e-9:
                stop = round(px * mult, 2); notes.append(f"{t} stop reset {od.get('stop')} -> {stop} (fill {px} vs expected {exp})")
            pos = {"ticker": t, "shares": sh, "entry_price": px, "entry_date": today, "cost": round(cost, 2), "stop": stop,
                   "stop_type": od.get("stop_type"), "target": od.get("target"), "note": od.get("note"), "rules": od.get("rules"),
                   "expected_entry": exp, "high_watermark_stop_raised": False}
            L["positions"].append(pos)
            f = dict(od); f.update(fill_price=px, shares=sh, fill_date=today, filled_at="open", stop=stop); o["filled"].append(f)
            notes.append(f"FILL BUY {t} {sh} @ {px} cost {cost:.2f}")
        else:
            notes.append(f"{t} waits next session"); new.append(od)
    o["pending"] = new
    if L["spy_start"] is None and any(f.get("fill_date") == today and f["side"] == "BUY" for f in o["filled"]):
        L["spy_start"] = spy["o"]
    # 3) daily checks
    for p in list(L["positions"]):
        t = p["ticker"]; b = bar(t, today); fresh = p["entry_date"] == today
        if b is None:
            notes.append(f"NO BAR {t} {today}: kept last mark {p.get('last_close')}"); continue
        if p.get("stop") is not None and p.get("stop_type") == "intraday" and b["l"] <= p["stop"]:
            fp = min(p["stop"], b["o"]); pnl = (fp - p["entry_price"]) * p["shares"]; L["cash"] = round(L["cash"] + fp * p["shares"], 2)
            L["closed"].append({"ticker": t, "shares": p["shares"], "entry_price": p["entry_price"], "entry_date": p["entry_date"],
                                "exit_price": fp, "exit_date": today, "reason": "stop", "pnl": round(pnl, 2)})
            o["filled"].append({"side": "SELL", "ticker": t, "shares": p["shares"], "fill_price": fp, "fill_date": today,
                                "reason": "intraday stop touched (low %s)" % b["l"]})
            L["positions"].remove(p); notes.append(f"STOP {t} {p['shares']} @ {fp} pnl {pnl:.2f}"); continue
        if p.get("stop") is not None and p.get("stop_type") == "close" and b["c"] < p["stop"]:
            notes.append(f"CLOSE-STOP BREACH {t}: sell next open")
            p["pending_exit"] = f"Close {b['c']} < close-stop {p['stop']} on {today}; sell at next session open"
        if p.get("target") and b["h"] >= p["target"]:
            notes.append(f"TARGET TOUCH {t}!")
        e = p["entry_price"]; rules = p.get("rules")
        if rules and isinstance(rules, list):
            txt = " ".join(rules)
            if "+15%" in txt and b["c"] >= 1.15 * e: notes.append(f"RULE +15% {t} (breakeven needed)")
            if "+25% above fill price, sell HALF" in txt and b["h"] >= 1.25 * e: notes.append(f"RULE +25% sell half {t}!")
            thr = 1.20 if "+20%" in txt else (1.25 if "+25%" in txt else None)
            if thr:
                hc = max(p.get("highest_close", 0), b["c"]); p["highest_close"] = hc
                if b["c"] >= thr * e and not p.get("breakeven"):
                    p["breakeven"] = True; p["stop"] = max(p["stop"] if p.get("stop") is not None else e, e)
                    notes.append(f"RULE breakeven {t} stop->{p['stop']}")
                if p.get("breakeven"): p["stop"] = max(p["stop"], round(0.8 * hc, 2))
            if "2x fill" in txt and b["c"] >= 2 * e: notes.append(f"RULE 2x sell half {t}!")
        pb = bar(t, prev)
        chg = (b["c"] / pb["c"] - 1) * 100 if pb else 0.0
        if fresh: chg = (b["c"] / p["entry_price"] - 1) * 100
        if abs(chg) >= 15: notes.append(f"BIG MOVE {t} {chg:.1f}%")
        p["last_close"] = b["c"]
    L["cash"] = round(L["cash"], 2)
    mv = sum(p["shares"] * p.get("last_close", p["entry_price"]) for p in L["positions"]); eq = round(L["cash"] + mv, 2)
    sp = round((spy["c"] / L["spy_start"] - 1) * 100, 2) if L["spy_start"] else 0
    row = f"{today},{eq},{L['cash']},{len(L['positions'])},{sp}"
    return {"orders": o, "ledger": L, "equity_row": row, "notes": notes,
            "summary": {"equity": eq, "cash": L["cash"], "open": len(L["positions"]), "spy_pct": sp,
                        "ret_pct": round((eq / START_EQUITY - 1) * 100, 2)}}
