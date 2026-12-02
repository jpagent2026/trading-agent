"""Challenge-book and Turtle-book session logic (fills, stops, marks, equity rows, Turtle signals)."""
from __future__ import annotations

import pytest

from cron.ledgers import challenge, turtle_book
from cron.ledgers.tests import helpers as H


def _run(bot="dan", books=None, bars=None):
    bk = (books or H.challenge_books())[bot]
    return challenge.run_book(bot, bk["orders"], bk["ledger"], challenge.index_bars(bars or H.challenge_bars()), H.TODAY, H.PREV)


def test_buy_received_before_open_fills_at_open_and_later_one_waits():
    r = _run()
    filled = [f for f in r["orders"]["filled"] if f["side"] == "BUY"]
    assert [(f["ticker"], f["fill_price"], f["shares"]) for f in filled] == [("AAA", 50.5, round(200 / 50.5, 4))]
    assert [o["ticker"] for o in r["orders"]["pending"]] == ["GGG"]               # received 10:15 ET today
    rej = {(o["ticker"], o["rejected"]) for o in r["orders"]["rejected"]}
    assert rej == {("ZZZ", "sell of unheld name"), ("AAA", "buy larger than cash")}


def test_intraday_stop_close_stop_breach_and_pending_exit():
    r = _run(); L = r["ledger"]
    closed = {c["ticker"]: c for c in L["closed"]}
    assert closed["BBB"]["exit_price"] == 18.0 and closed["BBB"]["reason"] == "stop"      # min(stop, open)
    assert closed["DDD"]["exit_price"] == 9.5 and closed["DDD"]["reason"].startswith("close-stop breach")
    ccc = next(p for p in L["positions"] if p["ticker"] == "CCC")
    assert "sell at next session open" in ccc["pending_exit"] and ccc["last_close"] == 95.0


def test_rules_breakeven_target_and_big_move_notes():
    r = _run()
    eee = next(p for p in r["ledger"]["positions"] if p["ticker"] == "EEE")
    assert eee["breakeven"] is True and eee["stop"] == max(30.0, round(0.8 * 37.0, 2)) and eee["highest_close"] == 37.0
    assert "TARGET TOUCH EEE!" in r["notes"] and any(n.startswith("BIG MOVE EEE") for n in r["notes"])


def test_marks_and_equity_row_format():
    r = _run(); L = r["ledger"]
    mv = sum(p["shares"] * p["last_close"] for p in L["positions"])
    eq = round(L["cash"] + mv, 2)
    sp = round((739.1 / 749.66 - 1) * 100, 2)
    assert r["equity_row"] == f"{H.TODAY},{eq},{L['cash']},{len(L['positions'])},{sp}"


def test_growth_stop_reset_uses_85pct_and_spy_start_set_on_first_buy():
    r = _run("growth")
    p = r["ledger"]["positions"][0]
    assert p["stop"] == round(41.0 * 0.85, 2) and r["ledger"]["spy_start"] == 733.0
    assert any("stop reset" in n for n in r["notes"])


def test_standing_condition_is_never_auto_filled():
    r = _run("buffett")
    assert [o["ticker"] for o in r["orders"]["pending"]] == ["DECK"] and r["ledger"]["positions"] == []
    bars = H.challenge_bars(); bars["DECK"][1]["o"] = 77.0
    r = _run("buffett", bars=bars)
    assert "WOULD FILL (unexpected)" in r["notes"] and r["ledger"]["positions"] == []


def test_missing_bar_waits_instead_of_crashing():
    bars = H.challenge_bars(); del bars["AAA"]; del bars["EEE"]
    r = _run(bars=bars)
    assert "AAA" in [o["ticker"] for o in r["orders"]["pending"]]
    assert any(n.startswith("NO BAR EEE") for n in r["notes"])
    bars2 = H.challenge_bars(); del bars2["SPY"]
    with pytest.raises(ValueError):
        _run(bars=bars2)


def test_inputs_not_mutated():
    books = H.challenge_books(); before = repr(books["dan"])
    _run(books=books)
    assert repr(books["dan"]) == before


# ------------------------------------------------------------------ Turtle
def _session(btc_through=H.PREV, etf=None, btc=None):
    e, b = H.turtle_bars()
    etf = etf or e; btc = btc or b
    return turtle_book.run_session(H.turtle_books(etf), etf, btc, H.TODAY, btc_through), etf


def test_turtle_breakout_entry_and_trail_exit():
    res, etf = _session()
    t = res["turtle"]
    assert [x["ticker"] for x in t["trades"]] == ["GLD"] and t["trades"][0]["reason"] == "trail"
    pos = t["ledger"]["positions"]
    assert [p["ticker"] for p in pos] == ["QQQ"]
    q = turtle_book.prep(turtle_book.bars_to_series(etf["QQQ"]))[-1]
    assert pos[0]["entry"] == pytest.approx(max(q["Open"], q["entry_lvl"]) * (1 + turtle_book.SLIP))
    assert pos[0]["fixed"] == pytest.approx(max(q["Open"], q["entry_lvl"]) - 2 * q["atr"])
    row = t["equity_row"].split(",")
    assert row[0] == H.TODAY and row[3] == "1" and row[2] == f"{t['ledger']['cash']:.2f}"


def test_turtle_same_bar_stop():
    e, b = H.turtle_bars()
    # QQQ breaks out and then collapses through its 10-day low on the same bar
    q = e["QQQ"][-1]; lows = [x["l"] for x in e["QQQ"][-11:-1]]
    q["l"] = min(lows) * 0.9
    res, _ = _session(etf=e)
    assert any(x["reason"] == "same-bar" and x["ticker"] == "QQQ" for x in res["turtle"]["trades"])


def test_btc_book_processes_every_complete_utc_day_since_last_run():
    res, _ = _session(btc_through="2026-11-27")
    assert res["turtle-btc"]["days"] == ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-01"]
    assert res["turtle"]["days"] == [H.TODAY] and res["btc_through"] == "2026-11-30"
    res2, _ = _session(btc_through="2026-11-30")
    assert res2["turtle-btc"]["days"] == [H.TODAY]


def test_turtle_requires_todays_etf_bar():
    e, b = H.turtle_bars(); e["SPY"] = e["SPY"][:-1]
    with pytest.raises(ValueError):
        turtle_book.run_session(H.turtle_books(e), e, b, H.TODAY, H.PREV)
