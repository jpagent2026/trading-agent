"""Agent 200 hedge sleeve: hold an inverse ETF (HEDGE_TICKER, default SH) at a target weight
that follows Mark's regime call, as posted by Rook to POST /hedge.

Plain-English summary
---------------------
* Rook posts {"target_weight": 0 | 0.5 | 1.0, "regime": "RISK-ON" | "NEUTRAL" | "RISK-OFF", "source": "rook"}.
* Target dollar value of the sleeve:
      target_value = max(0, target_weight * equity - 0.01 * equity)
  i.e. (weight x equity) minus a cash buffer of 1% of equity, floored at 0. A weight of 0 gives 0 (sell all).
* Rebalance: compare the current SH market value with the target.
      gap = target_value - current_value
      target_value == 0 and shares held -> SELL all shares
      |gap| < 5% of target_value        -> do nothing (no-op, logged)
      gap > 0 -> BUY  floor(gap / price) shares   (market, DAY)
      gap < 0 -> SELL floor(-gap / price) shares  (market, DAY; never more than held)
  Whole shares only, rounded DOWN so a trade never overshoots the target.
* Regular trading hours only, read from the Alpaca clock. Outside RTH the target is stored with
  pending = 1 and applied by the app's existing 30-second scheduler loop (the exit-check thread) at the
  first tick on/after 9:45 ET while the Alpaca clock says the market is open. A new /hedge call during
  RTH applies immediately.
* Only HEDGE_TICKER gets the hedge treatment. It is exempt from the regime veto, the 25% position cap,
  1%-risk sizing, the stop-required rule (and with it the 1.5% minimum stop distance), the exit checks,
  the GTC stop renewal and the late-reject / reducing-sell stop restore. Everything else still applies:
  long only (shorts stay off), 3% daily-loss halt blocks hedge BUYS (hedge SELLs allowed), hedge buys count
  toward the 3-entries-a-day cap, and the sleeve counts as 1 of the 8 positions.
* Carve-out for every other buy: sizing_equity = max(0, equity - hedge_target_value), used for both the
  1% risk budget and the 25% cap (and as the notional ceiling for autonomy-mode buys).
"""
from __future__ import annotations

import hmac
import math
import os
import sqlite3
import threading
from datetime import datetime, time as dtime
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

ALLOWED_WEIGHTS = (0.0, 0.5, 1.0)
REGIME_WEIGHT = {"RISK-OFF": 1.0, "NEUTRAL": 0.5, "RISK-ON": 0.0}
CASH_BUFFER_PCT = 0.01
BAND_PCT = 0.05
HEDGE_ORDER_PREFIX = "a200h"
PENDING_APPLY_AFTER_ET = dtime(9, 45)   # same time as the morning exit check
HEDGE_LOCK = threading.Lock()
router = APIRouter()


def _m():
    import main
    return main


# ---------------------------------------------------------------- ticker
def hedge_ticker() -> str:
    raw = os.getenv("HEDGE_TICKER", "") or "SH"
    t = "".join(ch for ch in raw.strip().upper() if ch.isalnum() or ch in ".-")
    return t or "SH"


def is_hedge_ticker(symbol) -> bool:
    if not symbol:
        return False
    return str(symbol).strip().upper() == hedge_ticker()


# ---------------------------------------------------------------- math
def target_value(weight, equity) -> float:
    """(weight x equity) - 1% of equity, floored at 0."""
    w = float(weight or 0.0)
    e = float(equity or 0.0)
    if w <= 0 or e <= 0:
        return 0.0
    return max(0.0, w * e - CASH_BUFFER_PCT * e)


def plan_rebalance(current_value, target, price, held_qty) -> dict:
    """Pure decision: {"action": "buy"|"sell"|"noop", "qty": int, "reason": str, "gap": float}."""
    current_value = float(current_value or 0.0)
    target = float(target or 0.0)
    held = int(held_qty or 0)
    gap = target - current_value
    if target <= 0:
        if held > 0:
            return {"action": "sell", "qty": held, "reason": "target_zero_sell_all", "gap": gap}
        return {"action": "noop", "qty": 0, "reason": "target_zero_already_flat", "gap": gap}
    if abs(gap) < BAND_PCT * target:
        return {"action": "noop", "qty": 0, "reason": "within_5pct_band", "gap": gap}
    if price is None or float(price) <= 0:
        return {"action": "noop", "qty": 0, "reason": "no_price", "gap": gap}
    price = float(price)
    if gap > 0:
        qty = int(math.floor(gap / price))
        if qty <= 0:
            return {"action": "noop", "qty": 0, "reason": "gap_under_one_share", "gap": gap}
        return {"action": "buy", "qty": qty, "reason": "below_target", "gap": gap}
    qty = min(held, int(math.floor(-gap / price)))
    if qty <= 0:
        return {"action": "noop", "qty": 0, "reason": "gap_under_one_share", "gap": gap}
    return {"action": "sell", "qty": qty, "reason": "above_target", "gap": gap}


# ---------------------------------------------------------------- storage
def _connect():
    conn = sqlite3.connect(_m().DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_hedge_db():
    with _connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS hedge_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            ticker TEXT, target_weight REAL, regime TEXT, source TEXT,
            requested_at TEXT, request_seq INTEGER DEFAULT 0, pending INTEGER DEFAULT 0,
            last_rebalance_at TEXT, last_result TEXT, last_reason TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS hedge_rebalances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT, trigger TEXT, ticker TEXT, target_weight REAL, regime TEXT,
            equity REAL, target_value REAL, current_value REAL, price REAL, held_qty INTEGER,
            action TEXT, qty INTEGER, result TEXT, reason TEXT,
            client_order_id TEXT, order_id TEXT, halted_day INTEGER DEFAULT 0)""")
        conn.commit()


def get_state() -> Optional[dict]:
    init_hedge_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM hedge_state WHERE id = 1").fetchone()
    return dict(row) if row else None


def _now():
    m = _m()
    return datetime.now(m.ET)


def save_request(weight, regime, source) -> dict:
    """Store Rook's latest target. request_seq only increases when weight or regime changes, so a
    repeated identical /hedge post reuses the same client_order_id (idempotent)."""
    state = get_state()
    seq = int((state or {}).get("request_seq") or 0)
    changed = (state is None or float(state.get("target_weight") or 0) != float(weight)
               or (state.get("regime") or "") != regime or (state.get("ticker") or "") != hedge_ticker())
    if changed:
        seq += 1
    now = _now().isoformat()
    with _connect() as conn:
        conn.execute("""INSERT INTO hedge_state (id, ticker, target_weight, regime, source, requested_at, request_seq, pending)
                        VALUES (1, ?, ?, ?, ?, ?, ?, 1)
                        ON CONFLICT(id) DO UPDATE SET ticker=excluded.ticker, target_weight=excluded.target_weight,
                        regime=excluded.regime, source=excluded.source, requested_at=excluded.requested_at,
                        request_seq=excluded.request_seq, pending=1""",
                     (hedge_ticker(), float(weight), regime, source, now, seq))
        conn.commit()
    return get_state()


def _set_state(**fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _connect() as conn:
        conn.execute(f"UPDATE hedge_state SET {cols} WHERE id = 1", tuple(fields.values()))
        conn.commit()


def log_rebalance(**row) -> dict:
    init_hedge_db()
    row.setdefault("time", _now().isoformat())
    cols = ", ".join(row.keys())
    qs = ", ".join("?" for _ in row)
    with _connect() as conn:
        cur = conn.execute(f"INSERT INTO hedge_rebalances ({cols}) VALUES ({qs})", tuple(row.values()))
        conn.commit()
        row["id"] = cur.lastrowid
    print(f"HEDGE_REBALANCE trigger={row.get('trigger')} ticker={row.get('ticker')} "
          f"weight={row.get('target_weight')} action={row.get('action')} qty={row.get('qty')} "
          f"result={row.get('result')} reason={row.get('reason')}")
    return row


def recent_rebalances(limit=20):
    init_hedge_db()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM hedge_rebalances ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows]


def submitted_with_client_id(coid) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT 1 FROM hedge_rebalances WHERE client_order_id = ? AND result = 'submitted'",
                           (coid,)).fetchone()
    return row is not None


def hedge_client_order_id(day, seq, side, qty) -> str:
    """Deterministic: same day + same request_seq + same side + same qty -> same id."""
    return f"{HEDGE_ORDER_PREFIX}-{day.strftime('%Y%m%d')}-{int(seq)}-{side[0]}{int(qty)}"[:48]


# ---------------------------------------------------------------- carve-out
def current_target_value(equity) -> float:
    try:
        state = get_state()
    except Exception:
        return 0.0
    if not state or (state.get("ticker") or hedge_ticker()) != hedge_ticker():
        return 0.0
    return target_value(state.get("target_weight") or 0.0, equity)


def sizing_equity(equity) -> float:
    """Equity a NON-hedge buy may size against: max(0, equity - hedge_target_value)."""
    e = float(equity or 0.0)
    return max(0.0, e - current_target_value(e))


# ---------------------------------------------------------------- rebalance
def _position(client, ticker):
    try:
        return client.get_open_position(ticker)
    except Exception:
        return None


def _f(v):
    try:
        if v is None:
            return None
        x = float(v)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def rebalance(client=None, trigger="hedge_post", now=None) -> dict:
    """Bring the sleeve to its stored target once. Never raises; always logs a ledger row."""
    m = _m()
    with HEDGE_LOCK:
        state = get_state()
        ticker = hedge_ticker()
        base = {"trigger": trigger, "ticker": ticker}
        if not state:
            return {"result": "skipped", "reason": "no_target_set"}
        base.update(target_weight=state.get("target_weight"), regime=state.get("regime"))
        now = now or _now()
        try:
            client = client or m.get_trading_client()
            # Paper-only guard (same check autonomy mode uses).
            try:
                import autonomy as _autonomy
                perr = _autonomy.paper_only_error(client)
            except Exception:
                perr = None
            if perr:
                row = log_rebalance(**base, action="none", qty=0, result="blocked", reason=perr.get("reason"))
                _set_state(pending=0, last_rebalance_at=now.isoformat(), last_result="blocked", last_reason=row["reason"])
                return row
            if not m.is_market_open(client):
                row = log_rebalance(**base, action="none", qty=0, result="deferred",
                                    reason="outside_regular_hours: target stored, applies at the next in-hours check (>= 9:45 ET)")
                _set_state(pending=1, last_result="deferred", last_reason="outside_regular_hours")
                return row
            account = client.get_account()
            equity = _f(account.equity) or 0.0
            tgt = target_value(state.get("target_weight") or 0.0, equity)
            pos = _position(client, ticker)
            held = int(_f(getattr(pos, "qty", 0)) or 0) if pos is not None else 0
            held = max(held, 0)
            price = m.latest_trade_price(ticker)
            if price is None and pos is not None:
                price = _f(getattr(pos, "current_price", None))
            mv = _f(getattr(pos, "market_value", None)) if pos is not None else None
            current = mv if mv is not None else (held * price if (held and price) else 0.0)
            plan = plan_rebalance(current, tgt, price, held)
            base.update(equity=equity, target_value=round(tgt, 2), current_value=round(current, 2),
                        price=price, held_qty=held, action=plan["action"], qty=plan["qty"])
            can_trade, _chg = m.check_daily_loss_limit(client)
            halted = not can_trade
            base["halted_day"] = 1 if halted else 0

            def finish(result, reason, **extra):
                row = log_rebalance(**base, result=result, reason=reason, **extra)
                _set_state(pending=0, last_rebalance_at=now.isoformat(), last_result=result, last_reason=reason)
                return row

            if plan["action"] == "noop":
                return finish("noop", plan["reason"])
            if m.has_pending_order(client, ticker):
                return finish("skipped", "pending_order_exists")
            if plan["action"] == "buy":
                if halted:
                    return finish("skipped", "daily_loss_limit: hedge buys blocked on halt days (sells allowed)")
                try:
                    import autonomy as _autonomy
                    if _autonomy.kill_is_on():
                        return finish("skipped", "autonomy_kill_switch_on: hedge buys blocked")
                except Exception:
                    pass
                if m.count_entry_trades_today(client) >= m.MAX_TRADES_PER_DAY:
                    return finish("skipped", f"max_trades_per_day ({m.MAX_TRADES_PER_DAY}) reached")
                if held <= 0 and m.get_open_positions_count(client) >= m.MAX_POSITIONS:
                    return finish("skipped", f"max_positions ({m.MAX_POSITIONS}) reached")
            coid = hedge_client_order_id(now.date(), state.get("request_seq") or 0, plan["action"], plan["qty"])
            if submitted_with_client_id(coid):
                return finish("duplicate", "same client_order_id already submitted; no new order", client_order_id=coid)
            from alpaca.trading.requests import MarketOrderRequest
            from alpaca.trading.enums import OrderSide, TimeInForce
            side = OrderSide.BUY if plan["action"] == "buy" else OrderSide.SELL
            req = MarketOrderRequest(symbol=ticker, qty=plan["qty"], side=side,
                                     time_in_force=TimeInForce.DAY, client_order_id=coid)
            try:
                order = client.submit_order(req)
            except Exception as e:
                msg = str(e)
                if "client_order_id" in msg.lower() and "unique" in msg.lower():
                    return finish("duplicate", "Alpaca already has this client_order_id; no new order",
                                  client_order_id=coid)
                return finish("error", f"submit_failed: {type(e).__name__}: {msg[:200]}", client_order_id=coid)
            return finish("submitted", plan["reason"], client_order_id=coid,
                          order_id=str(getattr(order, "id", "") or ""))
        except Exception as e:
            row = log_rebalance(**base, result="error", reason=f"{type(e).__name__}: {str(e)[:200]}")
            try:
                _set_state(pending=0, last_rebalance_at=now.isoformat(), last_result="error", last_reason=row["reason"])
            except Exception:
                pass
            return row


def pending_tick(now=None, client=None):
    """Called from the app's 30-second scheduler loop. Applies a stored (deferred) target at the
    first tick at/after 9:45 ET while the Alpaca clock says the market is open."""
    m = _m()
    try:
        state = get_state()
    except Exception:
        return None
    if not state or not state.get("pending"):
        return None
    now = now or _now()
    if now.time() < PENDING_APPLY_AFTER_ET:
        return None
    client = client or m.get_trading_client()
    if not m.is_market_open(client):
        return None
    return rebalance(client, trigger="pending_target", now=now)


# ---------------------------------------------------------------- status
def status_block(client=None, account=None, positions=None) -> dict:
    ticker = hedge_ticker()
    state = None
    try:
        state = get_state()
    except Exception:
        pass
    out = {"ticker": ticker, "target_weight": None, "regime": None, "source": None, "requested_at": None,
           "pending": False, "current_value": None, "current_qty": 0, "target_value": None,
           "last_rebalance_at": None, "last_result": None, "last_reason": None,
           "rules": "exempt from regime veto, 25% cap, 1% risk sizing, stop rule, exit checks, stop renewal; "
                    "halt day blocks hedge buys only; counts toward 3 entries/day and 8 positions"}
    if state:
        out.update(target_weight=state.get("target_weight"), regime=state.get("regime"), source=state.get("source"),
                   requested_at=state.get("requested_at"), pending=bool(state.get("pending")),
                   last_rebalance_at=state.get("last_rebalance_at"), last_result=state.get("last_result"),
                   last_reason=state.get("last_reason"))
    try:
        if positions is not None:
            for p in positions:
                if is_hedge_ticker(getattr(p, "symbol", None)):
                    out["current_qty"] = _f(p.qty)
                    mv = _f(getattr(p, "market_value", None))
                    if mv is None:
                        cp = _f(getattr(p, "current_price", None))
                        mv = (cp * _f(p.qty)) if cp is not None else None
                    out["current_value"] = round(mv, 2) if mv is not None else None
            if out["current_value"] is None:
                out["current_value"] = 0.0
        if account is not None and state:
            out["target_value"] = round(target_value(state.get("target_weight") or 0.0, _f(account.equity) or 0.0), 2)
    except Exception as e:
        out["error"] = type(e).__name__
    return out


# ---------------------------------------------------------------- auth + endpoint
def hedge_auth_error(request: Request) -> Optional[JSONResponse]:
    """/approve has no auth of its own today, so /hedge matches it by default. If HEDGE_API_KEY is set
    (opt-in; Bishop does not set Railway vars) a matching X-Hedge-Key header is required."""
    expected = os.getenv("HEDGE_API_KEY", "")
    if not expected:
        return None
    provided = request.headers.get("x-hedge-key", "")
    auth = request.headers.get("authorization", "")
    if not provided and auth.lower().startswith("bearer "):
        provided = auth[7:].strip()
    if provided and hmac.compare_digest(provided.encode(), expected.encode()):
        return None
    return JSONResponse(status_code=401, content={"status": "error", "reason": "unauthorized",
                                                  "message": "missing or wrong hedge key"})


def _reject(reason, message, status_code=422):
    return JSONResponse(status_code=status_code, content={"status": "rejected", "reason": reason, "message": message})


@router.post("/hedge")
async def post_hedge(request: Request):
    err = hedge_auth_error(request)
    if err:
        return err
    try:
        data = await request.json()
    except Exception:
        return _reject("bad_json", "body must be JSON")
    if not isinstance(data, dict):
        return _reject("bad_json", "body must be a JSON object")
    raw_w = data.get("target_weight")
    if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)):
        return _reject("bad_weight", "target_weight must be one of 0, 0.5, 1.0")
    w = float(raw_w)
    if w not in ALLOWED_WEIGHTS:
        return _reject("bad_weight", "target_weight must be one of 0, 0.5, 1.0")
    regime = str(data.get("regime") or "").strip().upper()
    if regime not in REGIME_WEIGHT:
        return _reject("bad_regime", "regime must be RISK-OFF, NEUTRAL or RISK-ON")
    if REGIME_WEIGHT[regime] != w:
        return _reject("weight_regime_mismatch",
                       f"regime {regime} maps to weight {REGIME_WEIGHT[regime]}, not {w}")
    source = str(data.get("source") or "").strip()
    if not source:
        return _reject("source_required", "source is required (e.g. \"rook\")")
    state = save_request(w, regime, source[:40])
    result = rebalance(trigger="hedge_post")
    return {"status": "ok", "ticker": hedge_ticker(), "target_weight": w, "regime": regime,
            "request_seq": state.get("request_seq"), "rebalance": result}


@router.get("/hedge")
async def get_hedge(limit: int = 20):
    return {"hedge": status_block(), "recent_rebalances": recent_rebalances(max(1, min(int(limit), 200)))}


def mount(app):
    app.include_router(router)
