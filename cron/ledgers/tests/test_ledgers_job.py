"""The daily run end to end with a fake Alpaca: trading-day skip, writes, idempotent reruns, syncs."""
from __future__ import annotations

import json

import pytest

from cron.ledgers import job
from cron.ledgers.store import Store
from cron.ledgers.tests import helpers as H


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ledgers")
    job.seed(s, H.seed_payload())
    return s


def snap():
    return {"equity": 1817.36, "trades": [
        {"symbol": "A", "status": "closed", "entry_time": "2026-12-01T15:00:00+00:00", "exit_time": "2026-12-01T16:00:00+00:00", "realized_pnl": -3.0}]}


def test_holiday_or_weekend_is_skipped_and_writes_nothing(store):
    before = store.bundle()
    md = H.FakeMD(holidays={"2026-12-01"})
    r = job.run_for_date(store, md, "2026-12-01")
    assert r["ok"] and "not a trading day" in r["skipped"]
    assert store.bundle() == before and not any(c[0] == "stock_bars" for c in md.calls)
    assert "not a trading day" in job.run_for_date(store, H.FakeMD(), "2026-12-05")["skipped"]


def test_run_writes_books_turtle_regime_and_summary(store):
    r = job.run_for_date(store, H.FakeMD(), H.TODAY, snap)
    assert r["ok"], r
    dan_eq = store.read_text("dan/equity.csv").splitlines()
    assert dan_eq[-1] == r["summary"]["challenge"]["dan"]["equity_row"] and dan_eq[-1].startswith(H.TODAY)
    assert store.read_text("turtle/equity.csv").splitlines()[-1].startswith(H.TODAY + ",")
    assert json.loads(store.read_text("turtle/trades.json"))[0]["ticker"] == "GLD"
    row = store.read_text("hk-regime/log.csv").splitlines()[-1].split(",")
    assert row[0] == H.TODAY and row[6:11] == ["1", "1", "-3.00", "n/a", "1817.36"]
    s = store.read_run(H.TODAY)
    assert s["dry_run"] is True and s["prev"] == H.PREV
    assert store.meta()["last_done"] == H.TODAY and store.meta()["btc_through"] == "2026-11-30"


def test_already_done_is_skipped_and_forced_rerun_is_identical(store):
    md = H.FakeMD()
    job.run_for_date(store, md, H.TODAY, snap)
    first = store.bundle()["files"]
    assert "already done" in job.run_for_date(store, md, H.TODAY, snap)["skipped"]
    r = job.run_for_date(store, md, H.TODAY, snap, force=True)
    assert r["ok"]
    assert store.bundle()["files"] == first      # restored from the pre-run snapshot, so no double rows


def test_failed_run_restores_state_and_records_error(store):
    before = store.bundle()["files"]
    md = H.FakeMD(); md.ch = {k: v for k, v in md.ch.items() if k != "SPY"}
    r = job.run_for_date(store, md, H.TODAY)
    assert not r["ok"] and "SPY" in r["error"]
    assert store.bundle()["files"] == before
    assert "SPY" in store.read_run(H.TODAY, "error.json")["error"]
    assert job.run_for_date(store, H.FakeMD(), H.TODAY)["ok"]            # a later good run clears the error
    assert store.read_run(H.TODAY, "error.json") is None


def test_not_seeded_and_seed_day_refused(tmp_path):
    s = Store(tmp_path / "x")
    assert job.run_for_date(s, H.FakeMD(), H.TODAY)["error"] == "not seeded yet"
    job.seed(s, H.seed_payload(as_of=H.TODAY))
    assert "already done" in job.run_for_date(s, H.FakeMD(), H.TODAY)["skipped"]
    assert "seed day" in job.run_for_date(s, H.FakeMD(), H.TODAY, force=True)["error"]


def test_seed_refuses_overwrite_without_replace_and_validates(store):
    with pytest.raises(job.SyncError):
        job.seed(store, H.seed_payload())
    p = H.seed_payload(); p["replace"] = True
    assert job.seed(store, p)["ok"]
    bad = H.seed_payload(); bad["replace"] = True; del bad["books"]["dan"]
    with pytest.raises(job.SyncError):
        job.seed(store, bad)
    bad2 = H.seed_payload(); bad2["replace"] = True; bad2["as_of"] = "yesterday"
    with pytest.raises(job.SyncError):
        job.seed(store, bad2)


def test_pending_sync_is_additive_and_idempotent(store):
    new = {"side": "BUY", "ticker": "AAA", "dollars": 100, "received": "2026-12-01T08:00-05:00", "stop": 45.0}
    old = H.challenge_books()["dan"]["orders"]["pending"]
    r = job.merge_pending(store, {"kind": "pending", "books": {"dan": {"pending": old + [new]}}})
    assert r["added"] == {"dan": ["AAA"]}
    assert job.merge_pending(store, {"kind": "pending", "books": {"dan": {"pending": old + [new]}}})["added"] == {}
    # after the run, filled/rejected orders are remembered, so resending the morning list adds nothing
    job.run_for_date(store, H.FakeMD(), H.TODAY)
    assert job.merge_pending(store, {"kind": "pending", "books": {"dan": {"pending": old + [new]}}})["added"] == {}
    with pytest.raises(job.SyncError):
        job.merge_pending(store, {"books": {"nobody": {"pending": []}}})
    with pytest.raises(job.SyncError):
        job.merge_pending(store, {"books": {"dan": {"pending": [{"side": "BUY", "ticker": "X"}]}}})


def test_mark_label_from_sync_lands_in_the_regime_row(store):
    job.merge_pending(store, {"kind": "pending", "books": {}, "mark": {"date": H.TODAY, "regime": "RISK-OFF (upgrade watch)",
                                                                       "top_sectors_1mo": "XLC|XLY|XLP", "bottom_sectors_1mo": "XLK|XLE|XLI"}})
    job.run_for_date(store, H.FakeMD(), H.TODAY)
    row = store.read_text("hk-regime/log.csv").splitlines()[-1]
    assert row.startswith(f"{H.TODAY},RISK-OFF (upgrade watch),XLC|XLY|XLP,XLK|XLE|XLI,")


def test_hk_snapshot_failure_only_blanks_hk_columns(store):
    def boom():
        raise RuntimeError("HK down")
    r = job.run_for_date(store, H.FakeMD(), H.TODAY, boom)
    assert r["ok"] and r["summary"]["regime_row"]["hk_equity"] == "n/a"
