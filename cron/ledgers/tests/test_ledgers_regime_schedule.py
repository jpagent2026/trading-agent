"""HK regime log row, and the trading-day / daylight-saving scheduling."""
from __future__ import annotations

from datetime import datetime, timezone

from cron.ledgers import regime_log, schedule


def test_pct_change_close_to_close():
    s = [{"d": "2026-11-30", "Close": 658.15}, {"d": "2026-12-01", "Close": 670.0}]
    assert regime_log.pct_change(s, "2026-12-01") == round((670.0 / 658.15 - 1) * 100, 2)
    assert regime_log.pct_change(s, "2026-11-30") is None and regime_log.pct_change(s, "2026-12-02") is None


def test_hk_activity_uses_new_york_dates():
    trades = [
        {"symbol": "A", "status": "closed", "entry_time": "2026-12-01T14:35:00+00:00", "exit_time": "2026-12-01T15:00:00+00:00", "realized_pnl": -2.5},
        {"symbol": "B", "status": "open", "entry_time": "2026-12-01T20:30:00+00:00", "exit_time": None, "realized_pnl": 0},
        {"symbol": "C", "status": "closed", "entry_time": "2026-11-30T15:00:00+00:00", "exit_time": "2026-12-02T01:30:00+00:00", "realized_pnl": 4.0},
        {"symbol": "D", "status": "rejected", "entry_time": "2026-12-01T15:00:00+00:00", "realized_pnl": 0},
    ]
    a = regime_log.hk_activity(trades, "2026-12-01")
    # C's exit at 01:30 UTC Dec 2 is 8:30 PM ET Dec 1
    assert a["opened"] == 2 and a["closed"] == 2 and a["realized_usd"] == 1.5
    assert a["opened_symbols"] == ["A", "B"] and a["closed_symbols"] == ["A", "C"]


def test_row_fills_numbers_and_leaves_judgment_blank_without_mark():
    r = regime_log.build_row("2026-12-01", 1.8, 0.84, {"equity": 1817.36, "activity": {"opened": 0, "closed": 0, "realized_usd": 0.0}},
                             2000.0, 2000.0, None)
    assert [r[k] for k in regime_log.HEADER] == ["2026-12-01", "", "", "", "1.80", "0.84", "0", "0", "0.00", "n/a", "1817.36", "2000.00", "2000.00"]
    r2 = regime_log.build_row("2026-12-01", None, None, None, None, None,
                              {"regime": "RISK-OFF (upgrade watch)", "top_sectors_1mo": "XLC|XLY|XLP", "bottom_sectors_1mo": "XLK|XLE|XLI"})
    assert r2["regime"] == "RISK-OFF (upgrade watch)" and r2["hk_equity"] == "n/a" and r2["qqq_pct"] == ""


def test_append_keeps_other_rows_byte_for_byte_and_replaces_same_date():
    head = ",".join(regime_log.HEADER)
    text = head + "\n" + '2026-11-27,"RISK-OFF (x; y)",XLP,XLK,2.69,1.62,"8 tickers (A, B)",x,1,n/a,1,2000.00,2000.00\r\n'
    row = regime_log.build_row("2026-11-30", 1.1, 0.63, None, 2000.0, 2000.0, {"regime": "A, B"})
    out = regime_log.append_row(text, row)
    assert out.startswith(text) and out.endswith('2026-11-30,"A, B",,,1.10,0.63,n/a,n/a,n/a,n/a,n/a,2000.00,2000.00\n')
    out2 = regime_log.append_row(out, regime_log.build_row("2026-11-30", 1.2, 0.63, None, 2000.0, 2000.0, None))
    assert out2.count("2026-11-30,") == 1 and ",1.20," in out2 and out2.startswith(text)


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_due_in_new_york_time_winter_and_summer():
    # winter (EST, UTC-5): 21:30 UTC = 4:30 PM ET
    assert schedule.due(_utc(2026, 12, 1, 21, 30), None) == "2026-12-01"
    assert schedule.due(_utc(2026, 12, 1, 20, 30), None) is None             # 3:30 PM ET
    # summer (EDT, UTC-4): 20:30 UTC = 4:30 PM ET
    assert schedule.due(_utc(2026, 7, 1, 20, 30), None) == "2026-07-01"
    assert schedule.due(_utc(2026, 7, 1, 20, 29), None) is None
    # DST switch days
    assert schedule.due(_utc(2026, 3, 9, 20, 30), None) == "2026-03-09"      # Mon after spring-forward (Mar 8)
    assert schedule.due(_utc(2026, 11, 2, 21, 30), None) == "2026-11-02"     # Mon after fall-back (Nov 1)
    assert schedule.due(_utc(2026, 11, 2, 20, 30), None) is None


def test_due_skips_weekends_done_days_and_after_catch_up_limit():
    assert schedule.due(_utc(2026, 12, 5, 21, 30), None) is None             # Saturday
    assert schedule.due(_utc(2026, 12, 1, 21, 30), "2026-12-01") is None
    assert schedule.due(_utc(2026, 12, 2, 4, 45), None) is None              # 11:45 PM ET Dec 1 is past 11:30
    assert schedule.due(_utc(2026, 12, 2, 3, 0), None) == "2026-12-01"       # 10 PM ET catch-up


def test_standalone_cron_runs_only_the_right_utc_slot():
    assert schedule.cron_window_ok(_utc(2026, 12, 1, 21, 30)) and not schedule.cron_window_ok(_utc(2026, 12, 1, 20, 30))
    assert schedule.cron_window_ok(_utc(2026, 7, 1, 20, 30)) and not schedule.cron_window_ok(_utc(2026, 7, 1, 21, 30))
