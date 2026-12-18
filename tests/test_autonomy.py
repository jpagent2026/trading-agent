"""Autonomy mode: flag-off stays unchanged, flag-on judgment path, safeguards.

Alpaca is fully mocked: no network, no real orders, no live app calls.
"""
import importlib
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce

REPO_ROOT = Path(__file__).resolve().parents[1]
PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
KEY = "test-autonomy-key-do-not-log"


def main_module(tmp_path, monkeypatch, autonomy=False, api_key=KEY, kill=False):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    for var in ("RISK_PCT", "MAX_POSITION_PCT", "MIN_STOP_PCT", "MAX_TRADES_PER_DAY",
                "MAX_POSITIONS", "DAILY_LOSS_LIMIT_PCT", "SHORTS_ENABLED",
                "AUTONOMY_MODE", "AUTONOMY_API_KEY", "AUTONOMY_KILL", "AUTONOMY_START",
                "SUGGESTION_TTL_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    if autonomy:
        monkeypatch.setenv("AUTONOMY_MODE", "true")
    if api_key is not None:
        if api_key == "":
            monkeypatch.delenv("AUTONOMY_API_KEY", raising=False)
        else:
            monkeypatch.setenv("AUTONOMY_API_KEY", api_key)
    if kill:
        monkeypatch.setenv("AUTONOMY_KILL", "true")
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    for name in ("main", "autonomy"):
        sys.modules.pop(name, None)
    with patch.object(Path, "mkdir"):
        mod = importlib.import_module("main")
    monkeypatch.setattr(mod, "DB_PATH", tmp_path / "agent200.db")
    mod.init_db()
    mod.init_exit_checks_db()
    import autonomy as autonomy_mod
    monkeypatch.setattr(autonomy_mod, "_db_path", lambda: tmp_path / "agent200.db")
    # After patching path, re-init using the tmp db.
    autonomy_mod.init_autonomy_db()
    monkeypatch.setattr(mod, "shadow_regime", lambda: {"regime": "trend_up", "risk_on": "yes", "veto": False})
    monkeypatch.setattr(mod, "industry_note", lambda t: {})
    return mod


@pytest.fixture
def main(tmp_path, monkeypatch):
    mod = main_module(tmp_path, monkeypatch, autonomy=False)
    yield mod
    for name in ("main", "autonomy"):
        sys.modules.pop(name, None)


@pytest.fixture
def auto(tmp_path, monkeypatch):
    mod = main_module(tmp_path, monkeypatch, autonomy=True, api_key=KEY)
    yield mod
    for name in ("main", "autonomy"):
        sys.modules.pop(name, None)


def make_asset(symbol="AAPL", tradable=True, shortable=True, easy=True):
    return SimpleNamespace(symbol=symbol, tradable=tradable, shortable=shortable, easy_to_borrow=easy)


def make_client(equity="10000", buying_power="40000", last_equity="10000",
                position_qty=None, today_orders=None, paper=True, account_number="PA123456",
                last_price=100.0, tradable=True, shortable=True):
    client = MagicMock()
    client._base_url = PAPER_URL if paper else LIVE_URL
    client.base_url = client._base_url
    client.get_clock.return_value = SimpleNamespace(is_open=True)
    client.get_account.return_value = SimpleNamespace(
        equity=equity, buying_power=buying_power, last_equity=last_equity,
        account_number=account_number,
    )
    client.get_all_positions.return_value = []
    if position_qty is None:
        client.get_open_position.side_effect = Exception("position does not exist")
    else:
        client.get_open_position.return_value = SimpleNamespace(qty=str(position_qty))
    client.get_orders.return_value = list(today_orders or [])
    client.submit_order.return_value = SimpleNamespace(id="order-123", filled_avg_price=str(last_price))
    client.get_asset.return_value = make_asset(tradable=tradable, shortable=shortable, easy=shortable)
    client.get_order_by_client_id.side_effect = Exception("not found")
    client.get_order_by_id.return_value = SimpleNamespace(
        id="order-123", status="filled", filled_qty="0", qty="0", filled_avg_price=str(last_price),
    )
    return client


def headers(key=KEY):
    return {"Authorization": f"Bearer {key}"}


def latest_trade_patch(main, price=100.0):
    data_client = MagicMock()
    def _latest(req):
        sym = req.symbol_or_symbols
        if isinstance(sym, (list, tuple)):
            sym = sym[0]
        return {sym: SimpleNamespace(price=price)}
    data_client.get_stock_latest_trade.side_effect = _latest
    return patch("alpaca.data.historical.StockHistoricalDataClient", return_value=data_client)


def post_approve(main, client, body, trade_price=100.0):
    with patch.object(main, "get_trading_client", return_value=client), latest_trade_patch(main, trade_price):
        return TestClient(main.app).post("/approve", json=body)


def call(main, client, method, path, json=None, key=KEY, trade_price=100.0):
    with patch.object(main, "get_trading_client", return_value=client), \
         patch.object(main, "latest_trade_price", return_value=trade_price), \
         latest_trade_patch(main, trade_price):
        tc = TestClient(main.app)
        hdrs = headers(key) if key is not None else {}
        if method == "get":
            return tc.get(path, headers=hdrs)
        return tc.post(path, json=json or {}, headers=hdrs)


# --- Flag off: existing /approve behavior ------------------------------------

def test_flag_off_by_default(main):
    import autonomy
    assert autonomy.autonomy_mode_enabled() is False
    client = make_client()
    resp = post_approve(main, client, {"action": "buy", "ticker": "AAPL", "stop": 90})
    body = resp.json()
    assert body["status"] == "success" and body["qty"] >= 1
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.BUY and req.order_class == OrderClass.OTO


def test_flag_off_status_shows_autonomy_disabled(main):
    client = make_client()
    with patch.object(main, "get_trading_client", return_value=client):
        body = TestClient(main.app).get("/status").json()
    assert body["autonomy"]["enabled"] is False
    assert body["autonomy"]["kill"] is False
    assert body["max_positions"] == 8 and body["shorts_enabled"] is False


def test_flag_off_decision_endpoint_refuses_to_trade(main):
    client = make_client()
    resp = call(main, client, "post", "/autonomy/decision",
                {"action": "buy", "symbol": "AAPL", "qty": 5, "reasoning": "n/a"})
    assert resp.status_code == 409
    assert resp.json()["reason"] == "autonomy_disabled"
    client.submit_order.assert_not_called()


# --- Auth ---------------------------------------------------------------------

def test_autonomy_endpoints_reject_when_key_unset(tmp_path, monkeypatch):
    mod = main_module(tmp_path, monkeypatch, autonomy=True, api_key="")
    try:
        client = make_client()
        resp = call(mod, client, "get", "/autonomy/decisions", key=None)
        assert resp.status_code == 401
        assert resp.json()["reason"] == "autonomy_key_unset"
        resp = call(mod, client, "post", "/autonomy/decision",
                    {"action": "pass", "reasoning": "stand aside"}, key="whatever")
        assert resp.status_code == 401
        assert resp.json()["reason"] == "autonomy_key_unset"
        # The refusal must not echo a key.
        assert KEY not in resp.text
        assert "whatever" not in resp.text
    finally:
        for name in ("main", "autonomy"):
            sys.modules.pop(name, None)


def test_autonomy_endpoints_reject_bad_key(auto):
    client = make_client()
    resp = call(auto, client, "get", "/autonomy/suggestions", key="wrong-key")
    assert resp.status_code == 401
    assert resp.json()["reason"] == "unauthorized"
    assert "wrong-key" not in resp.text
    assert KEY not in resp.text


def test_autonomy_accepts_bearer_and_header(auto):
    client = make_client()
    with patch.object(auto, "get_trading_client", return_value=client):
        tc = TestClient(auto.app)
        r1 = tc.get("/autonomy/suggestions", headers={"Authorization": f"Bearer {KEY}"})
        r2 = tc.get("/autonomy/suggestions", headers={"X-Autonomy-Key": KEY})
    assert r1.status_code == 200 and r2.status_code == 200


# --- Paper-only ---------------------------------------------------------------

def test_paper_only_blocks_live_base_url(auto):
    client = make_client(paper=False, account_number="PA123")
    resp = call(auto, client, "post", "/autonomy/decision",
                {"action": "buy", "symbol": "AAPL", "qty": 1, "reasoning": "test live url"})
    assert resp.status_code == 403
    assert resp.json()["reason"] == "live_account_blocked"
    client.submit_order.assert_not_called()


def test_paper_only_blocks_live_looking_account_number(auto):
    client = make_client(paper=True, account_number="A12ABC")
    resp = call(auto, client, "post", "/autonomy/decision",
                {"action": "buy", "symbol": "AAPL", "qty": 1, "reasoning": "test live account"})
    assert resp.status_code == 403
    assert resp.json()["reason"] == "live_account_blocked"
    client.submit_order.assert_not_called()


def test_paper_only_allows_paper_account(auto):
    client = make_client(paper=True, account_number="PA999")
    resp = call(auto, client, "post", "/autonomy/decision",
                {"action": "buy", "symbol": "AAPL", "qty": 2, "reasoning": "paper is fine"})
    assert resp.status_code == 200 and resp.json()["status"] == "success"
    client.submit_order.assert_called_once()


# --- Flag on: rules bypassed --------------------------------------------------

def test_flag_on_approve_is_a_suggestion_not_an_order(auto):
    client = make_client()
    # Regime would veto, halt would fire, no stop — none of that should matter.
    auto.shadow_regime = lambda: {"regime": "volatile", "risk_on": "no", "veto": True}
    client.get_account.return_value = SimpleNamespace(
        equity="97000", buying_power="1000", last_equity="100000", account_number="PA123",
    )
    resp = post_approve(auto, client, {"action": "buy", "ticker": "NVDA"})  # no stop
    body = resp.json()
    assert body["status"] == "suggestion" and body["suggestion_id"].startswith("sug-")
    client.submit_order.assert_not_called()
    listed = call(auto, client, "get", "/autonomy/suggestions").json()["suggestions"]
    assert len(listed) == 1 and listed[0]["id"] == body["suggestion_id"]
    assert listed[0]["status"] == "pending"


def test_flag_on_decision_bypasses_risk_rules(auto):
    """1% sizing, 25% cap, 8-position cap, 3 entries/day, 1.5% min stop, halt, regime, required stop are off."""
    # Tiny stop (0.5% — would fail MIN_STOP_PCT), huge qty (would fail 1% and 25% cap),
    # already 8 positions, 3 fills today, halted day, RISK-OFF regime, no stop required.
    existing = [SimpleNamespace(symbol=f"T{i}", qty="1") for i in range(8)]
    client = make_client(equity="9700", buying_power="40000", last_equity="10000")
    client.get_all_positions.return_value = existing
    client.get_orders.return_value = [
        SimpleNamespace(id=f"b{i}", symbol=f"T{i}", side=OrderSide.BUY, status="filled",
                        order_type="market", legs=None) for i in range(3)
    ]
    auto.shadow_regime = lambda: {"regime": "volatile", "risk_on": "no", "veto": True}
    # 50 shares at $100 = $5,000, 51% of equity — over the old 25% cap and 1% risk.
    resp = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 50, "reasoning": "concentrated high-conviction long",
        "inputs_summary": "bypass test",
    }, trade_price=100.0)
    body = resp.json()
    assert resp.status_code == 200 and body["status"] == "success" and body["qty"] == 50
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.BUY and req.qty == 50


def test_flag_on_short_is_allowed_when_alpaca_says_shortable(auto):
    client = make_client(shortable=True)
    resp = call(auto, client, "post", "/autonomy/decision", {
        "action": "short", "symbol": "TSLA", "qty": 3, "stop": 110, "target": 90,
        "reasoning": "crowded long, fade the move",
    })
    assert resp.status_code == 200 and resp.json()["status"] == "success"
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.SELL and req.qty == 3
    assert req.order_class == OrderClass.BRACKET


def test_flag_on_short_still_respects_alpaca_shortability(auto):
    client = make_client(shortable=False)
    client.get_asset.return_value = make_asset(shortable=False, easy=False)
    resp = call(auto, client, "post", "/autonomy/decision", {
        "action": "short", "symbol": "XYZ", "qty": 3, "reasoning": "want a short",
    })
    assert resp.json()["reason"] == "not_shortable"
    client.submit_order.assert_not_called()


# --- Kill switch --------------------------------------------------------------

def test_kill_env_blocks_new_orders_but_allows_pass(tmp_path, monkeypatch):
    mod = main_module(tmp_path, monkeypatch, autonomy=True, kill=True)
    try:
        client = make_client()
        blocked = call(mod, client, "post", "/autonomy/decision", {
            "action": "buy", "symbol": "AAPL", "qty": 1, "reasoning": "should be blocked",
        })
        assert blocked.status_code == 409 and blocked.json()["reason"] == "kill_switch"
        client.submit_order.assert_not_called()
        passed = call(mod, client, "post", "/autonomy/decision", {
            "action": "pass", "reasoning": "standing aside while halted",
        })
        assert passed.status_code == 200 and passed.json()["result"] == "pass"
    finally:
        for name in ("main", "autonomy"):
            sys.modules.pop(name, None)


def test_kill_endpoint_persists_in_db_and_survives_check(auto):
    client = make_client()
    r = call(auto, client, "post", "/autonomy/kill", {"halt": True})
    assert r.status_code == 200 and r.json()["kill"]["halted"] is True and r.json()["kill"]["db"] is True
    # Same process, env kill is off, db kill still on
    import autonomy
    assert autonomy.kill_env_on() is False and autonomy.kill_is_on() is True
    blocked = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 1, "reasoning": "db kill",
    })
    assert blocked.json()["reason"] == "kill_switch"
    # Resume
    r = call(auto, client, "post", "/autonomy/kill", {"halt": False})
    assert r.json()["kill"]["halted"] is False
    ok = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 1, "reasoning": "resumed",
    })
    assert ok.json()["status"] == "success"


def test_flatten_only_runs_when_explicitly_true(auto):
    long = SimpleNamespace(symbol="AAPL", qty="5", avg_entry_price="100", current_price="101", unrealized_pl="5")
    client = make_client()
    client.get_all_positions.return_value = [long]
    client.get_open_position.side_effect = None
    client.get_open_position.return_value = SimpleNamespace(qty="5")
    # halt without flatten: no orders
    r = call(auto, client, "post", "/autonomy/kill", {"halt": True})
    assert r.json()["flatten"] is None
    client.submit_order.assert_not_called()
    # flatten=true places a sell and also halts
    r = call(auto, client, "post", "/autonomy/kill", {"halt": True, "flatten": True})
    assert r.json()["kill"]["halted"] is True
    assert r.json()["flatten"]["sent"][0]["symbol"] == "AAPL"
    assert r.json()["flatten"]["sent"][0]["action"] == "sell"
    assert client.submit_order.called
    req = client.submit_order.call_args.args[0]
    assert req.side == OrderSide.SELL and req.qty == 5


# --- Bug guard ----------------------------------------------------------------

def test_bug_guard_rejects_qty_zero_and_unknown_symbol_and_fat_limit_and_over_buying_power(auto):
    client = make_client(buying_power="1000")
    # qty 0
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 0, "reasoning": "zero",
    })
    assert r.status_code == 422 and r.json()["reason"] == "bug_guard"
    # unknown symbol
    client.get_asset.side_effect = Exception("asset not found")
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "NOTREAL", "qty": 1, "reasoning": "fake",
    })
    assert r.status_code == 422 and r.json()["detail"] == "unknown_symbol"
    client.get_asset.side_effect = None
    client.get_asset.return_value = make_asset()
    # limit 30% away from last 100
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 1, "order_type": "limit", "limit_price": 130,
        "reasoning": "fat finger",
    }, trade_price=100.0)
    assert r.status_code == 422 and r.json()["detail"] == "limit_far_from_last"
    # notional 50 * 100 = 5000 > buying_power 1000
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 50, "reasoning": "too big",
    }, trade_price=100.0)
    assert r.status_code == 422 and r.json()["detail"] == "notional_exceeds_buying_power"
    client.submit_order.assert_not_called()


# --- Pass logging, decisions GET, dedupe --------------------------------------

def test_pass_is_logged_and_places_no_order(auto):
    client = make_client()
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "pass", "symbol": "AAPL", "reasoning": "setup is not clean",
        "inputs_summary": {"regime": "choppy"}, "confidence": "low",
    })
    body = r.json()
    assert r.status_code == 200 and body["result"] == "pass" and body["decision_id"]
    client.submit_order.assert_not_called()
    listed = call(auto, client, "get", "/autonomy/decisions").json()["decisions"]
    assert listed[0]["action"] == "pass" and "setup is not clean" in listed[0]["reasoning"]
    one = call(auto, client, "get", f"/autonomy/decisions/{body['decision_id']}")
    assert one.status_code == 200 and one.json()["decision"]["id"] == body["decision_id"]
    filtered = call(auto, client, "get", "/autonomy/decisions?action=pass&symbol=AAPL")
    assert len(filtered.json()["decisions"]) == 1


def test_client_decision_id_is_deduped(auto):
    client = make_client()
    body = {"action": "buy", "symbol": "AAPL", "qty": 2, "reasoning": "first",
            "client_decision_id": "duck-2026-11-28-aapl-1"}
    r1 = call(auto, client, "post", "/autonomy/decision", body)
    r2 = call(auto, client, "post", "/autonomy/decision", body)
    assert r1.json()["status"] == "success"
    assert r2.json()["status"] == "duplicate"
    assert r2.json()["decision"]["id"] == r1.json()["decision_id"]
    assert client.submit_order.call_count == 1


# --- Suggestions: take, resize, decline, expire -------------------------------

def test_suggestion_take_resize_decline_expire(auto, monkeypatch):
    client = make_client()
    monkeypatch.setenv("SUGGESTION_TTL_SECONDS", "4")
    # take
    sug = post_approve(auto, client, {"action": "buy", "ticker": "AAPL", "stop": 90, "qty": 5}).json()
    sid = sug["suggestion_id"]
    taken = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 5, "stop": 90, "reasoning": "agree with Rook",
        "suggestion_id": sid,
    })
    assert taken.json()["suggestion_resolution"] == "taken"
    # resize
    sug2 = post_approve(auto, client, {"action": "buy", "ticker": "MSFT", "stop": 80, "qty": 10}).json()
    resized = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "MSFT", "qty": 4, "stop": 80, "reasoning": "smaller size",
        "suggestion_id": sug2["suggestion_id"],
    })
    assert resized.json()["suggestion_resolution"] == "resized"
    # decline
    sug3 = post_approve(auto, client, {"action": "buy", "ticker": "NVDA", "stop": 140}).json()
    declined = call(auto, client, "post", "/autonomy/decision", {
        "action": "pass", "symbol": "NVDA", "reasoning": "thesis is stale",
        "suggestion_id": sug3["suggestion_id"],
    })
    assert declined.json()["suggestion_resolution"] == "declined"
    client.submit_order  # NVDA pass placed nothing extra after two buys
    # expire
    import autonomy
    past = (datetime.now(auto.ET) - timedelta(hours=1)).isoformat()
    sug4 = post_approve(auto, client, {"action": "buy", "ticker": "AMD", "stop": 90}).json()
    # Force expiry in the db
    with autonomy._connect() as conn:
        conn.execute("UPDATE autonomy_suggestions SET expires_at = ? WHERE id = ?",
                     (past, sug4["suggestion_id"]))
        conn.commit()
    expired = call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AMD", "qty": 1, "reasoning": "too late",
        "suggestion_id": sug4["suggestion_id"],
    })
    assert expired.status_code == 409 and expired.json()["reason"] == "suggestion_expired"
    listed = call(auto, client, "get", "/autonomy/suggestions").json()["suggestions"]
    by_id = {s["id"]: s for s in listed}
    assert by_id[sid]["status"] == "taken"
    assert by_id[sug2["suggestion_id"]]["status"] == "resized"
    assert by_id[sug3["suggestion_id"]]["status"] == "declined"
    assert by_id[sug4["suggestion_id"]]["status"] == "expired"


# --- Partial-sell stop restore in both modes ----------------------------------

def _stop_order(oid="stop-1", symbol="AAPL", qty=8, price=90):
    return SimpleNamespace(
        id=oid, symbol=symbol, side=OrderSide.SELL, status="new",
        order_type="stop", qty=qty, filled_qty=0, stop_price=price, legs=None,
    )


def test_partial_sell_restore_in_rules_mode(main):
    stop = _stop_order()
    client = make_client(position_qty=8, today_orders=[stop], paper=True)
    # After the sell of 3, 5 shares remain.
    def after_sell_qty(ticker):
        # first calls (pre-sell) return 8; follow-up can be set later
        return 8
    resp = post_approve(main, client, {"action": "sell", "ticker": "AAPL", "qty": 3})
    assert resp.json()["status"] == "success" and resp.json()["qty"] == 3
    client.cancel_order_by_id.assert_called_with("stop-1")
    # Only the market sell was submitted during /approve; restore waits for follow-up.
    sell_req = client.submit_order.call_args.args[0]
    assert sell_req.side == OrderSide.SELL and sell_req.qty == 3 and sell_req.time_in_force == TimeInForce.DAY
    assert sell_req.client_order_id
    # Simulate: sell filled, 5 shares left, no working stop.
    sell = SimpleNamespace(id="order-123", status="filled", qty=3, filled_qty=3, filled_avg_price="101")
    client.get_order_by_id.return_value = sell
    client.get_order_by_client_id.side_effect = Exception("not found")
    client.get_open_position.side_effect = None
    client.get_open_position.return_value = SimpleNamespace(qty="5")
    client.get_orders.return_value = []  # no working stop, no open sell
    client.submit_order.reset_mock()
    results = main.process_exit_followups(client=client)
    assert results and results[0]["done"] is True
    restore = client.submit_order.call_args.args[0]
    assert restore.side == OrderSide.SELL and restore.time_in_force == TimeInForce.GTC
    assert restore.qty == 5 and float(restore.stop_price) == 90
    assert str(restore.client_order_id).startswith("a200xr")
    # Second follow-up / restore is skipped because a working stop now exists.
    client.get_orders.return_value = [
        SimpleNamespace(id="restored", symbol="AAPL", side=OrderSide.SELL, status="new",
                        order_type="stop", qty=5, filled_qty=0, stop_price=90, legs=None),
    ]
    client.submit_order.reset_mock()
    again = main.place_restored_stop(client, "AAPL", 5, 90, "approve:AAPL")
    assert again["outcome"] == "skipped" and again["detail"] == "already_protected"
    client.submit_order.assert_not_called()


def test_partial_sell_restore_in_autonomy_mode(auto):
    stop = _stop_order(qty=10, price=48)
    client = make_client(position_qty=10, today_orders=[stop])
    client.get_open_position.side_effect = None
    client.get_open_position.return_value = SimpleNamespace(qty="10")
    r = call(auto, client, "post", "/autonomy/decision", {
        "action": "sell", "symbol": "AAPL", "qty": 4, "reasoning": "trim into strength",
    })
    assert r.json()["status"] == "success" and r.json()["qty"] == 4
    sell_req = client.submit_order.call_args.args[0]
    assert sell_req.qty == 4
    client.get_order_by_id.return_value = SimpleNamespace(
        id="order-123", status="filled", qty=4, filled_qty=4, filled_avg_price="52",
    )
    client.get_open_position.return_value = SimpleNamespace(qty="6")
    client.get_orders.return_value = []
    client.get_order_by_client_id.side_effect = Exception("not found")
    client.submit_order.reset_mock()
    results = auto.process_exit_followups(client=client)
    assert results and results[0]["restore"]["outcome"] == "restored"
    restore = client.submit_order.call_args.args[0]
    assert restore.qty == 6 and float(restore.stop_price) == 48 and restore.time_in_force == TimeInForce.GTC


def test_late_reject_of_partial_sell_restores_full_remaining_qty(main):
    stop = _stop_order(qty=8, price=90)
    client = make_client(position_qty=8, today_orders=[stop])
    assert post_approve(main, client, {"action": "sell", "ticker": "AAPL", "qty": 3}).json()["status"] == "success"
    # Late reject: all 8 shares still held
    client.get_order_by_id.return_value = SimpleNamespace(
        id="order-123", status="rejected", qty=3, filled_qty=0, filled_avg_price=None,
    )
    client.get_open_position.side_effect = None
    client.get_open_position.return_value = SimpleNamespace(qty="8")
    client.get_orders.return_value = []
    client.get_order_by_client_id.side_effect = Exception("not found")
    client.submit_order.reset_mock()
    results = main.process_exit_followups(client=client)
    restore = client.submit_order.call_args.args[0]
    assert results[0]["status"] == "rejected"
    assert restore.qty == 8 and float(restore.stop_price) == 90


# --- /compare -----------------------------------------------------------------

def test_compare_math_and_era_split(auto, monkeypatch):
    import autonomy
    monkeypatch.setenv("AUTONOMY_START", "2026-11-20T00:00:00-05:00")
    # Rules era: buy AAPL 10 @ 100, sell 10 @ 110 -> +100; buy MSFT 5 @ 50, sell 5 @ 40 -> -50
    # Autonomy era: buy NVDA 2 @ 140, still open (unrealized +20 from the mock position)
    with autonomy._connect() as conn:
        rows = [
            ("2026-11-10T10:00:00-05:00", "rules", "approve", "buy", "AAPL", 10, 100, None, None, None),
            ("2026-11-12T10:00:00-05:00", "rules", "approve", "sell", "AAPL", 10, 110, None, None, None),
            ("2026-11-14T10:00:00-05:00", "rules", "approve", "buy", "MSFT", 5, 50, None, None, None),
            ("2026-11-16T10:00:00-05:00", "rules", "approve", "sell", "MSFT", 5, 40, None, None, None),
            ("2026-11-21T10:00:00-05:00", "autonomy", "decision", "buy", "NVDA", 2, 140, None, None, None),
        ]
        for r in rows:
            conn.execute(
                "INSERT INTO trade_events (time, mode, source, action, symbol, qty, price, stop, target, realized_pl) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r,
            )
        conn.execute("INSERT INTO autonomy_equity (time, equity, source) VALUES (?, ?, ?)",
                     ("2026-11-10T09:00:00-05:00", 3000, "test"))
        conn.execute("INSERT INTO autonomy_equity (time, equity, source) VALUES (?, ?, ?)",
                     ("2026-11-16T16:00:00-05:00", 3050, "test"))
        conn.execute("INSERT INTO autonomy_equity (time, equity, source) VALUES (?, ?, ?)",
                     ("2026-11-21T16:00:00-05:00", 3100, "test"))
        conn.commit()
    pos = [SimpleNamespace(symbol="NVDA", qty="2", avg_entry_price="140", current_price="150", unrealized_pl="20")]
    client = make_client()
    client.get_all_positions.return_value = pos
    with patch.object(autonomy, "_spy_return", return_value=-2.0):
        report = autonomy.compare_report(client)
    rules = report["rules"]
    auto_s = report["autonomy"]
    assert rules["trades"] == 2 and rules["closed_trades"] == 2
    assert rules["realized_pl"] == 50  # +100 - 50
    assert rules["hit_rate"] == 0.5
    assert rules["expectancy"] == 25
    assert rules["max_drawdown"] == 0.0 or rules["max_drawdown"] <= 0
    assert rules["sample"] == "too early to judge"
    assert auto_s["trades"] == 1 and auto_s["closed_trades"] == 0
    assert auto_s["unrealized_pl"] == 20
    assert report["autonomy_start"].startswith("2026-11-20")
    # GET /compare
    with patch.object(auto, "get_trading_client", return_value=client), \
         patch.object(autonomy, "_spy_return", return_value=-2.0):
        body = TestClient(auto.app).get("/compare").json()
    assert body["rules"]["closed_trades"] == 2
    assert body["autonomy"]["trades"] == 1


# --- /status block and entry with own stop/target -----------------------------

def test_status_autonomy_block_and_decision_records_plan(auto):
    client = make_client()
    call(auto, client, "post", "/autonomy/decision", {
        "action": "buy", "symbol": "AAPL", "qty": 4, "stop": 95, "target": 120,
        "time_exit": 7, "reasoning": "my own levels, not 2R/10-day",
        "confidence": "high",
    })
    with patch.object(auto, "get_trading_client", return_value=client):
        body = TestClient(auto.app).get("/status").json()
    block = body["autonomy"]
    assert block["enabled"] is True
    assert block["counts"]["decisions"] == 1 and block["counts"]["orders"] == 1
    assert block["last_decision_at"]
    plan = auto.open_plan_for("AAPL")
    assert plan["mode"] == "autonomy"
    assert float(plan["original_stop"]) == 95 and float(plan["target"]) == 120
    assert int(plan["time_exit_sessions"]) == 7
    # Exit checks use those levels, not 2R / 10 sessions.
    position = SimpleNamespace(symbol="AAPL", qty="4", avg_entry_price="100")
    from datetime import date
    ev = auto.evaluate_position(client, position, plan, [], date(2026, 12, 1), 120.0)
    assert ev["reason"] == "target" and ev["target"] == 120


def test_paper_guard_accepts_alpaca_baseurl_enum():
    from alpaca.common.enums import BaseURL
    import autonomy as _a

    class _C:
        _base_url = BaseURL.TRADING_PAPER

        def get_account(self):
            return None

    class _L:
        _base_url = BaseURL.TRADING_LIVE

        def get_account(self):
            return None

    assert _a.paper_only_error(_C()) is None
    assert _a.paper_only_error(_L())["reason"] == "live_account_blocked"
