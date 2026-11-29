"""Halted-day /approve sells that close or reduce an existing long.

Alpaca is fully mocked: no network, no real orders."""
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from alpaca.trading.enums import OrderSide, OrderType, TimeInForce

REPO_ROOT = Path(__file__).resolve().parents[1]


def main_module(tmp_path, monkeypatch):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    for var in ("RISK_PCT", "MAX_POSITION_PCT", "MIN_STOP_PCT", "MAX_TRADES_PER_DAY",
                "MAX_POSITIONS", "DAILY_LOSS_LIMIT_PCT", "SHORTS_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    sys.modules.pop("main", None)
    with patch.object(Path, "mkdir"):
        mod = importlib.import_module("main")
    monkeypatch.setattr(mod, "DB_PATH", tmp_path / "agent200.db")
    mod.init_db()
    monkeypatch.setattr(mod, "shadow_regime", lambda: {"regime": "trend_up", "risk_on": "yes", "veto": False})
    monkeypatch.setattr(mod, "industry_note", lambda t: {})
    return mod


@pytest.fixture
def main(tmp_path, monkeypatch):
    mod = main_module(tmp_path, monkeypatch)
    yield mod
    sys.modules.pop("main", None)


def make_order(oid, side, status, order_type, symbol="AAPL", legs=None):
    return SimpleNamespace(id=oid, symbol=symbol, side=side, status=status,
                           order_type=order_type, legs=legs)


def make_client(equity="97000", last_equity="100000", position_qty=None, today_orders=None):
    """Default equity is past the 3% daily-loss halt (-3%)."""
    client = MagicMock()
    client.get_clock.return_value = SimpleNamespace(is_open=True)
    client.get_account.return_value = SimpleNamespace(equity=equity, last_equity=last_equity)
    client.get_all_positions.return_value = []
    if position_qty is None:
        client.get_open_position.side_effect = Exception("position does not exist")
    else:
        client.get_open_position.return_value = SimpleNamespace(qty=str(position_qty))
    client.get_orders.return_value = list(today_orders or [])
    client.submit_order.return_value = SimpleNamespace(id="order-123")
    return client


def post_approve(main, client, body, trade_price=100.0):
    data_client = MagicMock()
    data_client.get_stock_latest_trade.return_value = {body.get("ticker", "AAPL"): SimpleNamespace(price=trade_price)}
    with patch.object(main, "get_trading_client", return_value=client), \
         patch("alpaca.data.historical.StockHistoricalDataClient", return_value=data_client):
        return TestClient(main.app).post("/approve", json=body)


def test_halted_day_reducing_sell_is_accepted_and_logged(main):
    stop = make_order("stop-1", OrderSide.SELL, "new", OrderType.STOP)
    client = make_client(position_qty=8, today_orders=[stop])
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL"})
    body = resp.json()
    assert resp.status_code == 200
    assert body["status"] == "success" and body["qty"] == 8 and body["halted_day"] is True
    client.cancel_order_by_id.assert_called_with("stop-1")
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.SELL and req.qty == 8 and req.time_in_force == TimeInForce.DAY
    names = [c[0] for c in client.method_calls]
    assert names.index("cancel_order_by_id") < names.index("submit_order")
    logged = [r for r in main.SIGNAL_LOG if r["action"] == "sell" and r["result"] == "allowed"]
    assert logged and logged[-1]["halted_day"] is True
    assert "halted_day=True" in logged[-1]["reason"]


def test_halted_day_partial_reducing_sell_is_accepted(main):
    client = make_client(position_qty=8)
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL", "qty": 3})
    body = resp.json()
    assert body["status"] == "success" and body["qty"] == 3 and body["halted_day"] is True
    assert client.submit_order.call_args.args[0].qty == 3


def test_halted_day_oversize_sell_is_rejected(main):
    client = make_client(position_qty=8)
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL", "qty": 9})
    body = resp.json()
    assert body["status"] == "ignored" and body["reason"] == "qty_exceeds_position"
    client.submit_order.assert_not_called()
    client.cancel_order_by_id.assert_not_called()


def test_halted_day_sell_with_no_position_is_rejected(main):
    client = make_client(position_qty=None)
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL"})
    body = resp.json()
    assert body["status"] == "ignored" and body["reason"] == "no_position"
    client.submit_order.assert_not_called()


def test_halted_day_sell_of_a_short_is_rejected(main):
    client = make_client(position_qty=-5)
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL"})
    body = resp.json()
    assert body["status"] == "ignored" and body["reason"] == "no_position"
    client.submit_order.assert_not_called()


def test_halted_day_buy_is_still_blocked(main):
    client = make_client()
    resp = post_approve(main, client, {"action": "buy", "ticker": "AAPL", "stop": 90})
    body = resp.json()
    assert body["status"] == "halted" and body["reason"] == "daily_loss_limit"
    client.submit_order.assert_not_called()


def test_halted_day_short_and_cover_stay_blocked(main):
    client = make_client(position_qty=-5)
    for action in ("short", "cover"):
        client.submit_order.reset_mock()
        body = post_approve(main, client, {"action": action, "ticker": "AAPL", "stop": 110}).json()
        assert body["status"] == "halted" and body["reason"] == "daily_loss_limit"
        client.submit_order.assert_not_called()


def test_non_halt_sell_is_unchanged(main):
    stop = make_order("stop-1", OrderSide.SELL, "new", OrderType.STOP)
    client = make_client(equity="100000", last_equity="100000", position_qty=12, today_orders=[stop])
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL"})
    body = resp.json()
    assert resp.status_code == 200 and body["status"] == "success" and body["qty"] == 12
    assert "halted_day" not in body
    client.cancel_order_by_id.assert_called_with("stop-1")
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.SELL and req.qty == 12 and req.time_in_force == TimeInForce.DAY


def test_non_halt_buy_is_unchanged(main):
    client = make_client(equity="100000", last_equity="100000")
    resp = post_approve(main, client, {"action": "buy", "ticker": "AAPL", "stop": 90})
    body = resp.json()
    assert body["status"] == "success" and body["qty"] >= 1
    assert "halted_day" not in body
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.BUY
