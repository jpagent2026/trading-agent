"""Endpoints (token-gated), the in-process thread's start rules, and HK Connection's wiring."""
from __future__ import annotations

import inspect
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cron.ledgers import market, service
from cron.ledgers.config import LedgerSettings
from cron.ledgers.tests import helpers as H

TOKEN = "t" * 32


def settings(tmp_path, **kw):
    base = dict(enabled=True, dry_run=True, data_dir=Path(tmp_path) / "ledgers", token=TOKEN, key_id="research-key",
                secret_key="research-secret")
    base.update(kw)
    return LedgerSettings(**base)


def client_for(svc):
    app = FastAPI(); app.include_router(service.make_router(lambda: svc))
    return TestClient(app)


AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_defaults_are_off_and_dry_run(monkeypatch):
    for n in ("LEDGERS_ENABLED", "LEDGERS_DRY_RUN", "LEDGERS_TOKEN", "LEDGERS_ALPACA_KEY_ID"):
        monkeypatch.delenv(n, raising=False)
    s = LedgerSettings.from_env()
    assert s.enabled is False and s.dry_run is True and s.run_at == "16:30"
    assert service.LedgerService(s, md=H.FakeMD()).start() is False


def test_start_refuses_bad_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HK_ALPACA_PAPER_KEY_ID", "hk-trading-key")
    for kw, msg in [({"dry_run": False}, "LEDGERS_DRY_RUN=false"), ({"token": "short"}, "LEDGERS_TOKEN"),
                    ({"key_id": ""}, "LEDGERS_ALPACA_KEY_ID"), ({"run_at": "09:30"}, "LEDGERS_RUN_AT")]:
        svc = service.LedgerService(settings(tmp_path, **kw), md=H.FakeMD())
        assert svc.start() is False and msg in svc.last_error
    s = LedgerSettings.from_env(); s.key_id = "hk-trading-key"
    assert any("trading app" in p for p in s.problems())


def test_endpoints_need_the_token(tmp_path):
    svc = service.LedgerService(settings(tmp_path), md=H.FakeMD())
    c = client_for(svc)
    assert c.get("/ledgers/status").json()["dry_run"] is True
    for method, path in [("get", "/ledgers/files"), ("get", "/ledgers/output"), ("post", "/ledgers/run?date=2026-12-01")]:
        assert getattr(c, method)(path).status_code == 401
        assert getattr(c, method)(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert c.post("/ledgers/sync", json={"kind": "seed"}).status_code == 401
    off = client_for(service.LedgerService(settings(tmp_path, token=""), md=H.FakeMD()))
    assert off.get("/ledgers/files", headers=AUTH).status_code == 503


def test_seed_pending_run_and_read_back_over_http(tmp_path):
    svc = service.LedgerService(settings(tmp_path), md=H.FakeMD())
    c = client_for(svc)
    assert c.post("/ledgers/sync", json=H.seed_payload(), headers=AUTH).json()["seeded"] is True
    assert c.post("/ledgers/sync", json=H.seed_payload(), headers=AUTH).status_code == 422     # no silent overwrite
    r = c.post("/ledgers/sync", json={"kind": "pending", "books": {"theme": {"pending": [
        {"side": "BUY", "ticker": "AAA", "dollars": 100, "received": "2026-11-30T18:00-05:00", "stop": 45}]}}}, headers=AUTH)
    assert r.json()["added"] == {"theme": ["AAA"]}
    run = c.post("/ledgers/run?date=2026-12-01", headers=AUTH).json()
    assert run["ok"] and run["summary"]["challenge"]["theme"]["open"] == 1
    out = c.get("/ledgers/output", headers=AUTH).json()
    assert out["dry_run"] is True and out["date"] == "2026-12-01" and out["summary"]["regime_row"]["date"] == "2026-12-01"
    files = c.get("/ledgers/files", headers=AUTH).json()
    assert files["dry_run"] is True and "theme/ledger.json" in files["files"] and "hk-regime/log.csv" in files["files"]
    assert c.get("/ledgers/output?date=2026-11-02", headers=AUTH).status_code == 404
    st = c.get("/ledgers/status").json()
    assert st["last_done"] == "2026-12-01" and "files" not in st and TOKEN not in str(st) and "research-secret" not in str(st)


def test_tick_runs_once_at_430_et_and_skips_holidays(tmp_path):
    clock = {"t": datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc)}       # 4:00 PM ET
    svc = service.LedgerService(settings(tmp_path), md=H.FakeMD(), now=lambda: clock["t"])
    from cron.ledgers import job
    job.seed(svc.store, H.seed_payload())
    assert svc.tick() is None
    clock["t"] = datetime(2026, 12, 1, 21, 31, tzinfo=timezone.utc)       # 4:31 PM ET
    assert svc.tick()["ok"] and svc.store.meta()["last_done"] == "2026-12-01"
    assert svc.tick() is None                                            # once per day
    hol = service.LedgerService(settings(tmp_path / "h"), md=H.FakeMD(holidays={"2026-12-25"}),
                                now=lambda: datetime(2026, 12, 25, 21, 31, tzinfo=timezone.utc))
    job.seed(hol.store, H.seed_payload())
    assert "not a trading day" in hol.tick()["skipped"] and hol.store.read_run("2026-12-25") is None


def test_calendar_error_backs_off_and_reports(tmp_path):
    class Down(H.FakeMD):
        def is_trading_day(self, day):
            raise OSError("calendar down")
    svc = service.LedgerService(settings(tmp_path), md=Down(), now=lambda: datetime(2026, 12, 1, 21, 31, tzinfo=timezone.utc))
    assert svc.tick() is None and "calendar check failed" in svc.last_error
    assert svc._cal_wait_until is not None


def test_market_module_is_get_only_and_hides_keys():
    src = inspect.getsource(market)
    for verb in ('"POST"', '"DELETE"', '"PATCH"', '"PUT"', "/v2/orders", "/v2/positions", "/v2/account"):
        assert verb not in src
    calls = []

    def fetch(url, params, headers):
        calls.append((url, params)); return [{"date": "2026-12-01"}] if "calendar" in url else {"bars": {"SPY": [1]}, "next_page_token": None}
    md = market.MarketData("KEYID", "SECRET", fetch=fetch)
    assert "KEYID" not in repr(md) and "SECRET" not in repr(md)
    assert md.is_trading_day("2026-12-01") and not md.is_trading_day("2026-12-02")
    assert md.stock_bars(["SPY"], "2026-11-30", "split") == {"SPY": [1]}
    assert calls[-1][1]["feed"] == "sip" and "end" not in calls[-1][1]


def test_market_pagination():
    pages = iter([{"bars": {"SPY": [1]}, "next_page_token": "p2"}, {"bars": {"SPY": [2]}, "next_page_token": None}])
    md = market.MarketData("k", "s", fetch=lambda u, p, h: next(pages))
    assert md.stock_bars(["SPY"], "2025-01-01", "all") == {"SPY": [1, 2]}
