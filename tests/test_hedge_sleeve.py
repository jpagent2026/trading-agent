"""Hedge sleeve (POST /hedge, HEDGE_TICKER default SH). Alpaca is fully mocked: no network, no orders."""
import importlib
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import pytz
from fastapi.testclient import TestClient
from alpaca.trading.enums import OrderSide, TimeInForce

REPO_ROOT = Path(__file__).resolve().parents[1]
ET = pytz.timezone("America/New_York")
PAPER_URL = "https://paper-api.alpaca.markets"
MODS = ("main", "autonomy", "hedge")


def load(tmp_path, monkeypatch, hedge_ticker=None, hedge_key=None, autonomy=False, veto=False):
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "test-secret")
    for var in ("RISK_PCT", "MAX_POSITION_PCT", "MIN_STOP_PCT", "MAX_TRADES_PER_DAY", "MAX_POSITIONS",
                "DAILY_LOSS_LIMIT_PCT", "SHORTS_ENABLED", "AUTONOMY_MODE", "AUTONOMY_API_KEY", "AUTONOMY_KILL",
                "HEDGE_TICKER", "HEDGE_API_KEY", "APCA_API_BASE_URL", "ALPACA_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    if hedge_ticker:
        monkeypatch.setenv("HEDGE_TICKER", hedge_ticker)
    if hedge_key:
        monkeypatch.setenv("HEDGE_API_KEY", hedge_key)
    if autonomy:
        monkeypatch.setenv("AUTONOMY_MODE", "true")
        monkeypatch.setenv("AUTONOMY_API_KEY", "k-auto")
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    for name in MODS:
        sys.modules.pop(name, None)
    with patch.object(Path, "mkdir"):
        mod = importlib.import_module("main")
    monkeypatch.setattr(mod, "DB_PATH", tmp_path / "agent200.db")
    mod.init_db()
    mod.init_exit_checks_db()
    mod.init_stop_renewal_db()
    import autonomy as autonomy_mod
    monkeypatch.setattr(autonomy_mod, "_db_path", lambda: tmp_path / "agent200.db")
    autonomy_mod.init_autonomy_db()
    import hedge as hedge_mod
    hedge_mod.init_hedge_db()
    reading = {"regime": "volatile", "risk_on": "no", "veto": True} if veto else \
        {"regime": "trend_up", "risk_on": "yes", "veto": False}
    monkeypatch.setattr(mod, "shadow_regime", lambda: reading)
    monkeypatch.setattr(mod, "industry_note", lambda t: {})
    return mod


@pytest.fixture
def main(tmp_path, monkeypatch):
    yield load(tmp_path, monkeypatch)
    for name in MODS:
        sys.modules.pop(name, None)


@pytest.fixture
def loader(tmp_path, monkeypatch):
    def _f(**kw):
        return load(tmp_path, monkeypatch, **kw)
    yield _f
    for name in MODS:
        sys.modules.pop(name, None)


def order(symbol, side, status, order_type="market", oid=None, stop_price=None, coid=None):
    return SimpleNamespace(id=oid or f"{symbol}-{side}-{status}", symbol=symbol,
                           side=SimpleNamespace(value=side), status=SimpleNamespace(value=status),
                           order_type=SimpleNamespace(value=order_type), stop_price=stop_price, legs=None,
                           client_order_id=coid, qty="1", filled_qty="0", created_at=None, expires_at=None)


class Fake:
    """Small stand-in for alpaca-py's TradingClient (paper URL)."""

    def __init__(self, equity=3000.0, last_equity=None, is_open=True, positions=None, orders=None):
        self._base_url = PAPER_URL
        self.base_url = PAPER_URL
        self.equity = equity
        self.last_equity = equity if last_equity is None else last_equity
        self.is_open = is_open
        self.positions = {}
        for sym, qty, price in positions or []:
            self.add_position(sym, qty, price)
        self.orders = list(orders or [])
        self.submitted = []
        self.submit_error = None

    def add_position(self, sym, qty, price):
        self.positions[sym] = SimpleNamespace(symbol=sym, qty=str(qty), avg_entry_price=str(price),
                                              current_price=str(price), market_value=str(qty * price),
                                              unrealized_pl="0")

    def get_clock(self):
        return SimpleNamespace(is_open=self.is_open)

    def get_account(self):
        return SimpleNamespace(equity=str(self.equity), last_equity=str(self.last_equity),
                               buying_power=str(self.equity * 4), account_number="PA123")

    def get_all_positions(self):
        return list(self.positions.values())

    def get_open_position(self, sym):
        if sym not in self.positions:
            raise Exception("position does not exist")
        return self.positions[sym]

    def get_orders(self, req=None):
        return list(self.orders)

    def get_asset(self, sym):
        return SimpleNamespace(symbol=sym, tradable=True, shortable=True, easy_to_borrow=True)

    def submit_order(self, req):
        if self.submit_error:
            raise self.submit_error
        self.submitted.append(req)
        return SimpleNamespace(id=f"ord-{len(self.submitted)}", filled_avg_price=None)

    def cancel_order_by_id(self, oid):
        pass


def post_hedge(main, client, body, price=30.0, headers=None):
    with patch.object(main, "get_trading_client", return_value=client), \
         patch.object(main, "latest_trade_price", return_value=price):
        return TestClient(main.app).post("/hedge", json=body, headers=headers or {})


def post_approve(main, client, body, price=100.0):
    data_client = MagicMock()
    data_client.get_stock_latest_trade.side_effect = lambda req: {
        (req.symbol_or_symbols if isinstance(req.symbol_or_symbols, str) else req.symbol_or_symbols[0]):
            SimpleNamespace(price=price)}
    with patch.object(main, "get_trading_client", return_value=client), \
         patch.object(main, "latest_trade_price", return_value=price), \
         patch("alpaca.data.historical.StockHistoricalDataClient", return_value=data_client):
        return TestClient(main.app).post("/approve", json=body)


RISK_OFF = {"target_weight": 1.0, "regime": "RISK-OFF", "source": "rook"}
NEUTRAL = {"target_weight": 0.5, "regime": "NEUTRAL", "source": "rook"}
RISK_ON = {"target_weight": 0, "regime": "RISK-ON", "source": "rook"}


# ---------------------------------------------------------------- math
def test_target_value_formula_with_buffer():
    sys.path.insert(0, str(REPO_ROOT))
    import hedge
    assert hedge.target_value(1.0, 3000) == pytest.approx(2970.0)   # 3000 - 30
    assert hedge.target_value(0.5, 3000) == pytest.approx(1470.0)   # 1500 - 30
    assert hedge.target_value(0, 3000) == 0.0                       # floored at 0
    assert hedge.target_value(0.5, 0) == 0.0


def test_plan_buy_up_sell_down_band_zero():
    import hedge
    assert hedge.plan_rebalance(0, 2970, 30, 0) == {"action": "buy", "qty": 99, "reason": "below_target", "gap": 2970}
    p = hedge.plan_rebalance(2970, 1470, 30, 99)
    assert p["action"] == "sell" and p["qty"] == 50
    # 5% band: gap of 4.9% -> no-op; 5.1% -> trade
    assert hedge.plan_rebalance(1000 - 49, 1000, 10, 95)["action"] == "noop"
    assert hedge.plan_rebalance(1000 - 51, 1000, 10, 94)["action"] == "buy"
    assert hedge.plan_rebalance(1000 + 49, 1000, 10, 104)["reason"] == "within_5pct_band"
    assert hedge.plan_rebalance(1000 + 60, 1000, 10, 106) ["action"] == "sell"
    # zero target: sell everything, no band
    assert hedge.plan_rebalance(30, 0, 30, 1) == {"action": "sell", "qty": 1, "reason": "target_zero_sell_all", "gap": -30}
    assert hedge.plan_rebalance(0, 0, 30, 0)["action"] == "noop"
    # never sells more than held, rounds down
    assert hedge.plan_rebalance(100, 1000, 1000, 0)["reason"] == "gap_under_one_share"


def test_client_order_id_is_deterministic():
    import hedge
    from datetime import date
    a = hedge.hedge_client_order_id(date(2026, 12, 17), 3, "buy", 99)
    assert a == hedge.hedge_client_order_id(date(2026, 12, 17), 3, "buy", 99) == "a200h-20261217-3-b99"
    assert a != hedge.hedge_client_order_id(date(2026, 12, 17), 4, "buy", 99)


# ---------------------------------------------------------------- endpoint + rebalance
def test_post_hedge_buys_sh_market_day_no_stop(main):
    c = Fake(equity=3000)
    r = post_hedge(main, c, RISK_OFF, price=30.0)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["rebalance"]["result"] == "submitted"
    assert len(c.submitted) == 1
    req = c.submitted[0]
    assert req.symbol == "SH" and req.side == OrderSide.BUY and req.qty == 99
    assert req.time_in_force == TimeInForce.DAY and req.order_class is None and req.stop_loss is None
    assert req.client_order_id.startswith("a200h-")
    rows = main.__dict__["hedge_mod"].recent_rebalances()
    assert rows[0]["target_value"] == 2970.0 and rows[0]["action"] == "buy"


def test_sell_down_and_zero_target_sells_all(main):
    c = Fake(equity=3000, positions=[("SH", 99, 30.0)])
    r = post_hedge(main, c, NEUTRAL)
    assert r.json()["rebalance"]["result"] == "submitted"
    assert c.submitted[-1].side == OrderSide.SELL and c.submitted[-1].qty == 50
    c2 = Fake(equity=3000, positions=[("SH", 99, 30.0)])
    r = post_hedge(main, c2, RISK_ON)
    assert c2.submitted[-1].side == OrderSide.SELL and c2.submitted[-1].qty == 99
    assert r.json()["rebalance"]["reason"] == "target_zero_sell_all"


def test_within_band_is_logged_noop(main):
    c = Fake(equity=3000, positions=[("SH", 48, 30.0)])   # 1440 vs 1470 target: 2% gap
    r = post_hedge(main, c, NEUTRAL)
    rb = r.json()["rebalance"]
    assert rb["result"] == "noop" and rb["reason"] == "within_5pct_band"
    assert c.submitted == []
    assert main.hedge_mod.recent_rebalances()[0]["result"] == "noop"


def test_outside_rth_defers_then_pending_tick_applies(main):
    c = Fake(equity=3000, is_open=False)
    r = post_hedge(main, c, RISK_OFF)
    assert r.json()["rebalance"]["result"] == "deferred"
    assert c.submitted == []
    assert main.hedge_mod.get_state()["pending"] == 1
    early = ET.localize(datetime(2026, 12, 17, 9, 40))
    late = ET.localize(datetime(2026, 12, 17, 10, 0))
    with patch.object(main, "latest_trade_price", return_value=30.0):
        c.is_open = True
        assert main.hedge_mod.pending_tick(now=early, client=c) is None   # before 9:45 ET
        c.is_open = False
        assert main.hedge_mod.pending_tick(now=late, client=c) is None    # Alpaca clock says closed
        c.is_open = True
        row = main.hedge_mod.pending_tick(now=late, client=c)
        assert row["result"] == "submitted" and row["trigger"] == "pending_target"
        assert len(c.submitted) == 1
        assert main.hedge_mod.get_state()["pending"] == 0
        assert main.hedge_mod.pending_tick(now=late, client=c) is None    # applied once


@pytest.mark.parametrize("w", [0.25, 2, -1, "1", "0.5", True, None, 0.75])
def test_bad_weights_rejected_422(main, w):
    c = Fake()
    r = post_hedge(main, c, {"target_weight": w, "regime": "RISK-OFF", "source": "rook"})
    assert r.status_code == 422
    assert c.submitted == []


def test_bad_regime_mismatch_and_source_rejected(main):
    c = Fake()
    assert post_hedge(main, c, {"target_weight": 1.0, "regime": "BEAR", "source": "rook"}).status_code == 422
    assert post_hedge(main, c, {"target_weight": 1.0, "regime": "RISK-ON", "source": "rook"}).status_code == 422
    assert post_hedge(main, c, {"target_weight": 1.0, "regime": "RISK-OFF"}).status_code == 422
    assert c.submitted == []


def test_auth_matches_approve_when_no_key_set(main):
    # /approve has no auth header today; /hedge accepts the same unauthenticated call.
    c = Fake()
    assert post_hedge(main, c, RISK_OFF).status_code == 200


def test_auth_optional_key_enforced_when_set(loader):
    main = loader(hedge_key="hk-secret")
    c = Fake()
    assert post_hedge(main, c, RISK_OFF).status_code == 401
    assert post_hedge(main, c, RISK_OFF, headers={"X-Hedge-Key": "wrong"}).status_code == 401
    assert c.submitted == []
    assert post_hedge(main, c, RISK_OFF, headers={"X-Hedge-Key": "hk-secret"}).status_code == 200
    assert len(c.submitted) == 1


def test_idempotent_repeat_post(main):
    c = Fake(equity=3000)
    post_hedge(main, c, RISK_OFF)
    # The first order is still working: a repeat post sees the pending order and places nothing.
    c.orders.append(order("SH", "buy", "accepted"))
    r2 = post_hedge(main, c, RISK_OFF)
    assert r2.json()["rebalance"]["reason"] == "pending_order_exists"
    # Even if Alpaca had not listed it yet, the same client_order_id is not submitted twice.
    c.orders.clear()
    r3 = post_hedge(main, c, RISK_OFF)
    assert r3.json()["rebalance"]["result"] == "duplicate"
    assert len(c.submitted) == 1
    assert r2.json()["request_seq"] == r3.json()["request_seq"]


def test_duplicate_client_order_id_from_alpaca(main):
    c = Fake(equity=3000)
    c.submit_error = Exception('{"code":40010001,"message":"client_order_id must be unique"}')
    r = post_hedge(main, c, RISK_OFF)
    assert r.json()["rebalance"]["result"] == "duplicate"


# ---------------------------------------------------------------- halt day, entries cap, positions
def test_halt_day_blocks_hedge_buy_allows_hedge_sell(main):
    c = Fake(equity=2900, last_equity=3000)   # -3.33%
    r = post_hedge(main, c, RISK_OFF)
    assert r.json()["rebalance"]["result"] == "skipped"
    assert "daily_loss_limit" in r.json()["rebalance"]["reason"]
    assert c.submitted == []
    c2 = Fake(equity=2900, last_equity=3000, positions=[("SH", 96, 30.0)])
    r = post_hedge(main, c2, RISK_ON)
    assert r.json()["rebalance"]["result"] == "submitted"
    assert c2.submitted[0].side == OrderSide.SELL
    assert main.hedge_mod.recent_rebalances()[0]["halted_day"] == 1


def test_hedge_buy_respects_three_entries_cap(main):
    c = Fake(orders=[order(s, "buy", "filled") for s in ("AAPL", "MSFT", "NVDA")])
    r = post_hedge(main, c, RISK_OFF)
    assert "max_trades_per_day" in r.json()["rebalance"]["reason"]
    assert c.submitted == []


def test_hedge_buy_counts_toward_entries_cap_for_other_buys(main):
    c = Fake(equity=10000, orders=[order("SH", "buy", "filled"), order("AAPL", "buy", "filled"),
                                   order("MSFT", "buy", "filled")])
    r = post_approve(main, c, {"action": "buy", "ticker": "NVDA", "stop": 95})
    assert r.json()["reason"] == "max_trades"


def test_hedge_counts_as_one_of_eight_positions(main):
    others = [(f"T{i}", 1, 10.0) for i in range(7)]
    c = Fake(equity=10000, positions=others + [("SH", 10, 30.0)])
    r = post_approve(main, c, {"action": "buy", "ticker": "AAPL", "stop": 95})
    assert r.json()["reason"] == "max_positions"
    # 8 non-hedge positions and no SH yet: a new hedge position would be a 9th, so it is skipped.
    c2 = Fake(equity=10000, positions=[(f"T{i}", 1, 10.0) for i in range(8)])
    r = post_hedge(main, c2, NEUTRAL)
    assert "max_positions" in r.json()["rebalance"]["reason"]
    # Topping up an existing SH position does not add a position, so it is allowed.
    c3 = Fake(equity=10000, positions=others + [("SH", 10, 30.0)])
    r = post_hedge(main, c3, NEUTRAL)
    assert r.json()["rebalance"]["result"] == "submitted"


# ---------------------------------------------------------------- exemptions
def test_regime_veto_exempt_for_hedge_only(loader):
    main = loader(veto=True)
    c = Fake(equity=3000)
    r = post_hedge(main, c, RISK_OFF)
    assert r.json()["rebalance"]["result"] == "submitted"
    c2 = Fake(equity=3000)
    r = post_approve(main, c2, {"action": "buy", "ticker": "AAPL", "stop": 95})
    assert r.status_code == 409 and r.json()["reason"] == "regime_veto"
    assert c2.submitted == []


def test_cap_and_risk_sizing_exempt_for_hedge(main):
    # 99% of equity in one name: far over the 25% cap and not sized from a stop.
    c = Fake(equity=10000)
    post_hedge(main, c, RISK_OFF, price=50.0)
    assert c.submitted[0].qty == 198            # floor(9900 / 50)
    assert c.submitted[0].qty * 50 > 0.25 * 10000
    # Other tickers keep 1% risk + 25% cap (no hedge target -> full equity base).
    c2 = Fake(equity=10000)
    sys.modules["hedge"]._set_state(target_weight=0.0)
    post_approve(main, c2, {"action": "buy", "ticker": "AAPL", "stop": 95}, price=100.0)
    assert c2.submitted[0].qty == main.compute_qty(10000, 100, 95, main.RISK_PCT) == 20


def test_stop_rule_exempt_for_hedge_only(main):
    c = Fake(equity=3000)
    post_hedge(main, c, RISK_OFF)
    assert c.submitted[0].stop_loss is None
    c2 = Fake(equity=3000)
    r = post_approve(main, c2, {"action": "buy", "ticker": "AAPL"})
    assert r.status_code == 422 and r.json()["reason"] == "stop_required"
    # min-stop (1.5%) still applies to other tickers
    r = post_approve(main, c2, {"action": "buy", "ticker": "AAPL", "stop": 99.5}, price=100.0)
    assert r.status_code == 422


def test_approve_buy_of_hedge_ticker_is_reserved(main):
    c = Fake(equity=3000)
    r = post_approve(main, c, {"action": "buy", "ticker": "SH", "stop": 25}, price=30.0)
    assert r.status_code == 409 and r.json()["reason"] == "hedge_ticker_reserved"
    assert c.submitted == []


def _exit_harness(main, monkeypatch, symbols):
    sent, restored = [], []
    monkeypatch.setattr(main, "list_live_orders", lambda client, s: [])
    monkeypatch.setattr(main, "resolve_plan", lambda client, s, p, live, persist=True: {
        "entry_key": f"k-{s}", "original_stop": 50.0, "target": 200.0, "symbol": s})
    monkeypatch.setattr(main, "latest_trade_price", lambda s: 60.0)
    monkeypatch.setattr(main, "evaluate_position", lambda client, p, plan, live, today, price: {
        "symbol": str(p.symbol), "reason": "time_stop", "stop": 50.0, "target": 200.0,
        "sessions_held": 11, "plan_source": "test", "qty": 1})
    monkeypatch.setattr(main, "execute_exit", lambda client, d, sleep=None: (sent.append(d["symbol"]) or ("sent", "ok")))
    real_restore = main.place_restored_stop
    def fake_restore(client, s, qty, stop, key):
        if main.is_hedge_symbol(s):
            return real_restore(client, s, qty, stop, key)
        restored.append(s)
        return {"outcome": "skipped", "detail": "test", "qty": 0}
    monkeypatch.setattr(main, "place_restored_stop", fake_restore)
    c = Fake(equity=3000, positions=[(s, 5, 60.0) for s in symbols])
    summary = main.run_exit_checks(client=c, now=ET.localize(datetime(2026, 12, 17, 14, 0)), enabled=True,
                                   sleep=lambda s: None)
    return summary, sent, restored


def test_exit_checks_and_missing_stop_restore_skip_hedge_only(main, monkeypatch):
    summary, sent, restored = _exit_harness(main, monkeypatch, ["SH", "AAPL"])
    assert sent == ["AAPL"]
    assert restored == ["AAPL"]
    assert {"symbol": "SH", "reason": "hedge_sleeve_exempt"} in summary["skipped"]


def test_exit_checks_apply_to_sh_when_hedge_ticker_changed(loader, monkeypatch):
    main = loader(hedge_ticker="PSQ")
    summary, sent, restored = _exit_harness(main, monkeypatch, ["SH", "PSQ"])
    assert sent == ["SH"] and restored == ["SH"]


def test_stop_renewal_and_restores_skip_hedge_only(main):
    stops = [order("SH", "sell", "new", "stop", oid="s1", stop_price="25"),
             order("ORLY", "sell", "new", "stop", oid="s2", stop_price="88")]
    c = Fake()
    c.orders = stops
    assert [o.symbol for o in main.list_renewable_stops(c)] == ["ORLY"]
    assert main.place_restored_stop(c, "SH", 10, 25.0, "k")["detail"] == "hedge_sleeve_no_stop"
    main.EXIT_FOLLOWUPS.clear()
    main.enqueue_reducing_sell_followup("a200s-SH-1", "o1", "SH", 25.0, "k", 10, 5)
    assert main.EXIT_FOLLOWUPS == []
    main.enqueue_reducing_sell_followup("a200s-ORLY-1", "o2", "ORLY", 88.0, "k", 10, 5)
    assert len(main.EXIT_FOLLOWUPS) == 1
    main.EXIT_FOLLOWUPS.clear()
    assert main.handle_reducing_sell_followup(c, {"symbol": "SH", "client_order_id": "x"})["detail"] == "hedge_sleeve_no_stop"


def test_changed_hedge_ticker_gives_sh_no_exemption(loader):
    main = loader(hedge_ticker="PSQ", veto=True)
    c = Fake()
    c.orders = [order("SH", "sell", "new", "stop", oid="s1", stop_price="25")]
    assert [o.symbol for o in main.list_renewable_stops(c)] == ["SH"]
    assert main.is_hedge_symbol("PSQ") and not main.is_hedge_symbol("SH")
    # SH via /approve now meets the regime veto like any other ticker...
    r = post_approve(main, Fake(), {"action": "buy", "ticker": "SH", "stop": 25}, price=30.0)
    assert r.status_code == 409 and r.json()["reason"] == "regime_veto"
    # ...and /hedge trades PSQ instead.
    c2 = Fake(equity=3000)
    post_hedge(main, c2, RISK_OFF, price=30.0)
    assert c2.submitted[0].symbol == "PSQ"


def test_changed_hedge_ticker_sh_needs_stop(loader):
    main = loader(hedge_ticker="PSQ")
    r = post_approve(main, Fake(), {"action": "buy", "ticker": "SH"}, price=30.0)
    assert r.status_code == 422 and r.json()["reason"] == "stop_required"


# ---------------------------------------------------------------- carve-out
def test_carve_out_reduces_sizing_equity_for_other_buys(main):
    c = Fake(equity=10000)
    post_hedge(main, c, NEUTRAL, price=50.0)          # target = 5000 - 100 = 4900
    assert main.hedge_sizing_equity(10000) == pytest.approx(5100.0)
    c2 = Fake(equity=10000)
    r = post_approve(main, c2, {"action": "buy", "ticker": "AAPL", "stop": 95}, price=100.0)
    assert r.json()["status"] == "success"
    # 1% of 5100 = 51 -> 51 / 5 = 10 shares (25% cap of 5100 = 12 shares, not binding)
    assert c2.submitted[0].qty == 10 == main.compute_qty(5100, 100, 95, main.RISK_PCT)


def test_carve_out_full_hedge_leaves_little_room(main):
    c = Fake(equity=10000)
    post_hedge(main, c, RISK_OFF, price=50.0)          # target 9900 -> 100 left
    c2 = Fake(equity=10000)
    r = post_approve(main, c2, {"action": "buy", "ticker": "AAPL", "stop": 95}, price=100.0)
    assert r.json()["reason"] == "size_zero"            # 25% of 100 < one $100 share
    assert c2.submitted == []


def test_no_hedge_target_means_unchanged_sizing(main):
    assert main.hedge_sizing_equity(10000) == 10000


# ---------------------------------------------------------------- autonomy interplay
def test_autonomy_hedge_ticker_refused_and_carve_out_applies(loader, monkeypatch):
    main = loader(autonomy=True)
    import autonomy
    c = Fake(equity=10000)
    post_hedge(main, c, NEUTRAL, price=50.0)            # room = 5100
    monkeypatch.setattr(main, "latest_trade_price", lambda s: 100.0)
    out = autonomy.process_decision({"action": "buy", "symbol": "SH", "qty": 1, "reasoning": "x"}, client=Fake())
    assert out["reason"] == "hedge_ticker_reserved"
    out = autonomy.process_decision({"action": "buy", "symbol": "AAPL", "qty": 60, "reasoning": "x"}, client=Fake(equity=10000))
    assert out["reason"] == "hedge_carve_out"
    f = Fake(equity=10000)
    out = autonomy.process_decision({"action": "buy", "symbol": "AAPL", "qty": 50, "reasoning": "x"}, client=f)
    assert out["status"] == "success" and f.submitted[0].qty == 50


def test_hedge_works_same_in_autonomy_mode(loader):
    main = loader(autonomy=True)
    c = Fake(equity=3000)
    r = post_hedge(main, c, RISK_OFF)
    assert r.json()["rebalance"]["result"] == "submitted"


# ---------------------------------------------------------------- status / positions
def test_status_and_positions_show_hedge(main):
    c = Fake(equity=3000)
    post_hedge(main, c, NEUTRAL)
    c.add_position("SH", 49, 30.0)
    c.add_position("AAPL", 2, 100.0)
    with patch.object(main, "get_trading_client", return_value=c), \
         patch.object(main, "count_entry_trades_today", return_value=0), \
         patch.object(main, "exit_checks_summary", return_value={}):
        tc = TestClient(main.app)
        st = tc.get("/status").json()
        pos = tc.get("/positions").json()["positions"]
        hg = tc.get("/hedge").json()
    h = st["hedge"]
    assert h["ticker"] == "SH" and h["target_weight"] == 0.5 and h["regime"] == "NEUTRAL"
    assert h["current_value"] == 1470.0 and h["target_value"] == 1470.0
    assert h["last_rebalance_at"] and h["last_result"] == "submitted"
    flags = {p["symbol"]: p["hedge"] for p in pos}
    assert flags == {"SH": True, "AAPL": False}
    assert hg["recent_rebalances"][0]["result"] == "submitted"
